"""Tests for Spanish email parser and FastAPI web portal endpoints."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from dba_runner import web
from dba_runner.email_parser import parse_request_email


def test_parse_request_email_extracts_fields() -> None:
    sample_email = """
    De: Marlon Henao <marlon@example.com>
    CC: Carlos <carlos@example.com>; Ana <ana@example.com>
    Asunto: Ejecutar script en el ambiente • Producción • Calidad de Cuenta Demo
    IMPORTANTE! EJECUTAR EL SCRIPT A LAS 10PM
    Cuenta: Cuenta Demo
    Ambiente: • Producción • Calidad
    Nombre de la RDS: db-demo-prd, db-demo-uat
    Base de datos: DbFondos
    Caso cliente:
    [MKRS-5750: Limpiar fechas de vencimiento vencidas](https://example.com) [En proceso](https://example.com)
    Caso ARUS: N/A
    Usuario Caso ARUS: Marlon Henao
    Tipo modificación: Actualización de información en una tabla
    Scripts: Adjunto en este correo
    ActualizarFechaVtoCtaInv.sql
    """
    parsed = parse_request_email(sample_email)
    assert parsed["ticket_id"] == "MKRS-5750"
    assert "Limpiar fechas de vencimiento vencidas" in parsed["ticket_title"]
    assert parsed["account"] == "Cuenta Demo"
    assert parsed["database"] == "DbFondos"
    assert parsed["environments"] == ["prd", "uat"]
    assert parsed["scheduled_time"] == "22:00"
    assert parsed["script_name"] == "ActualizarFechaVtoCtaInv.sql"
    assert parsed["requester_email"] == "marlon@example.com"
    assert len(parsed["cc_emails"]) == 2


def test_web_index_and_health() -> None:
    client = TestClient(web.app)
    r_index = client.get("/")
    assert r_index.status_code == 200
    assert "DBA Script Automation" in r_index.text

    r_health = client.get("/api/health")
    assert r_health.status_code == 200
    assert r_health.json()["status"] == "ok"


def test_web_validate_sql_endpoint() -> None:
    client = TestClient(web.app)

    bad = client.post(
        "/api/validate-sql",
        data={"target_database": "DbFondos", "sql_content": "DROP TABLE dbo.Demo;"},
    )
    assert bad.status_code == 200
    assert bad.json()["ok"] is False
    assert bad.json()["errors"] >= 1

    good = client.post(
        "/api/validate-sql",
        data={
            "target_database": "DbFondos",
            "sql_content": "BEGIN TRAN; UPDATE dbo.T SET A = 1 WHERE Id = 1; COMMIT;",
        },
    )
    assert good.status_code == 200
    assert good.json()["ok"] is True
    assert good.json()["errors"] == 0


def test_web_upload_request_and_reject_traversal(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(web, "PROJECT_ROOT", tmp_path)
    (tmp_path / "requests").mkdir(parents=True, exist_ok=True)
    (tmp_path / "runs").mkdir(parents=True, exist_ok=True)

    client = TestClient(web.app)

    bad = client.post(
        "/api/requests/upload",
        data={
            "ticket_id": "../evil",
            "database": "DbFondos",
            "environments": "prd,uat",
            "sql_content": "SELECT 1;",
        },
    )
    assert bad.status_code == 400

    ok = client.post(
        "/api/requests/upload",
        data={
            "ticket_id": "MKRS-9001",
            "ticket_title": "Prueba UI",
            "account": "Cuenta Demo",
            "database": "DbFondos",
            "environments": "prd,uat",
            "script_name": "FixDemo.sql",
            "sql_content": "BEGIN TRAN; UPDATE dbo.T SET X=1 WHERE Id=5; COMMIT;",
        },
    )
    assert ok.status_code == 200
    body = ok.json()
    assert body["ok"] is True
    assert body["request_path"] == "requests/MKRS-9001/request.yaml"
    assert (tmp_path / "requests" / "MKRS-9001" / "request.yaml").exists()
    assert (tmp_path / "requests" / "MKRS-9001" / "FixDemo.sql").exists()

    runs_resp = client.get("/api/runs")
    assert runs_resp.status_code == 200
    gh_resp = client.get("/api/github/status")
    assert gh_resp.status_code == 200


def test_web_metrics_endpoint() -> None:
    client = TestClient(web.app)
    resp = client.get("/api/metrics")
    assert resp.status_code == 200
    data = resp.json()
    assert "total_requests" in data
    assert "total_runs" in data
    assert "success_rate_pct" in data
    assert "recent_series" in data


def test_resolve_env_overrides_and_databases_endpoint(tmp_path: Path) -> None:
    from dba_runner.cli import resolve_env_for_request
    from dba_runner.models import RequestSpec, TargetEnvConfig

    env_cfg = TargetEnvConfig(
        key="prd",
        display_name="Producción",
        provider="local_sqlserver",
        server="LOCAL",
        database="DbFondos_Lab_PRD",
        rds_identifier="lab",
    )
    req = RequestSpec(
        ticket_id="T-1",
        ticket_title="Demo",
        account="Demo",
        ar_ticket="N/A",
        requester_name="Test",
        requester_email="",
        cc_emails=[],
        modification_type="Update",
        database="PersonalFinances",
        environments=["prd"],
        script_path=tmp_path / "a.sql",
        backup_dir=r"D:\CustomBackups",
    )
    resolved = resolve_env_for_request(env_cfg, req)
    assert resolved.database == "PersonalFinances"
    assert resolved.backup_dir_override == r"D:\CustomBackups"

    client = TestClient(web.app)
    db_resp = client.get("/api/databases")
    assert db_resp.status_code == 200
    db_data = db_resp.json()
    assert "databases" in db_data
    assert "default_backup_dir" in db_data


def test_github_job_logs_endpoint(monkeypatch) -> None:
    monkeypatch.setattr(
        web.GitHubActionsClient,
        "get_job_logs",
        lambda self, job_id: {"ok": True, "job_id": job_id, "logs": "line1\nSQL> OK"},
    )
    client = TestClient(web.app)
    resp = client.get("/api/github/jobs/12345/logs")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["job_id"] == 12345
    assert "SQL> OK" in body["logs"]


def test_dba_approval_for_risky_sql(tmp_path: Path, monkeypatch) -> None:
    import argparse
    import yaml
    from dba_runner.cli import cmd_validate

    monkeypatch.setattr(web, "PROJECT_ROOT", tmp_path)
    (tmp_path / "requests").mkdir(parents=True, exist_ok=True)
    (tmp_path / "runs").mkdir(parents=True, exist_ok=True)

    client = TestClient(web.app)
    resp = client.post(
        "/api/requests/upload",
        data={
            "ticket_id": "RISK-1",
            "database": "DbFondos",
            "environments": "prd",
            "allow_risky_sql": "true",
            "script_name": "bulk.sql",
            "sql_content": "UPDATE dbo.CtaInversion SET Version = 1;",
        },
    )
    assert resp.status_code == 200
    req_file = tmp_path / "requests" / "RISK-1" / "request.yaml"
    saved = yaml.safe_load(req_file.read_text(encoding="utf-8"))
    assert saved["allow_risky_sql"] is True

    # Approved risky SQL passes cmd_validate (0)
    assert cmd_validate(argparse.Namespace(request=str(req_file))) == 0

    # Unapproved risky SQL fails cmd_validate (1)
    saved["allow_risky_sql"] = False
    req_file.write_text(yaml.safe_dump(saved), encoding="utf-8")
    assert cmd_validate(argparse.Namespace(request=str(req_file))) == 1


def test_multi_file_upload_validate_and_reports(tmp_path: Path, monkeypatch) -> None:
    import json
    from dba_runner.cli import load_request
    from dba_runner.models import (
        BackupResult,
        EnvironmentRunResult,
        ExecutionReport,
        ScriptExecResult,
    )
    from dba_runner.reporter import write_execution_artifacts

    monkeypatch.setattr(web, "PROJECT_ROOT", tmp_path)
    (tmp_path / "requests").mkdir(parents=True, exist_ok=True)
    (tmp_path / "runs").mkdir(parents=True, exist_ok=True)

    scripts = [
        {"name": "01_seguro.sql", "content": "BEGIN TRAN; UPDATE dbo.T SET A=1 WHERE Id=1; COMMIT;"},
        {"name": "02_riesgo.txt", "content": "UPDATE dbo.T SET Version = 2;"},
    ]
    client = TestClient(web.app)

    val_resp = client.post(
        "/api/validate-sql",
        data={"target_database": "DbFondos", "scripts_json": json.dumps(scripts)},
    )
    assert val_resp.status_code == 200
    vbody = val_resp.json()
    assert vbody["errors"] == 1
    assert vbody["filenames"] == ["01_seguro.sql", "02_riesgo.txt"]

    up_resp = client.post(
        "/api/requests/upload",
        data={
            "ticket_id": "MULTI-744",
            "database": "DbFondos",
            "environments": "prd",
            "allow_risky_sql": "true",
            "scripts_json": json.dumps(scripts),
        },
    )
    assert up_resp.status_code == 200
    ubody = up_resp.json()
    assert ubody["script_names"] == ["01_seguro.sql", "02_riesgo.txt"]

    spec = load_request(tmp_path / "requests" / "MULTI-744" / "request.yaml")
    assert [p.name for p in spec.script_paths] == ["01_seguro.sql", "02_riesgo.txt"]

    report = ExecutionReport(
        run_id="20261210_150000_multi1",
        profile="local_lab",
        dry_run=True,
        started_at="2026-12-10T15:00:00-05:00",
        finished_at="2026-12-10T15:00:05-05:00",
        overall_success=True,
        request=spec,
        validation_findings=[],
        env_results=[
            EnvironmentRunResult(
                env_key="prd",
                display_name="Producción",
                rds_identifier="db-prd",
                database_name="DbFondos",
                initial_status="available",
                was_started=False,
                backup=BackupResult(
                    task_id="10",
                    task_type="BACKUP_DB",
                    database_name="DbFondos",
                    percent_complete=100,
                    duration_seconds=1.0,
                    lifecycle="SUCCESS",
                    backup_location="C:\\SQL Server\\Backup\\demo.bak",
                    details="OK",
                    timestamp="2026-12-10T15:00:01-05:00",
                ),
                script_execs=[
                    ScriptExecResult("01_seguro.sql", True, 0, 0.2, "2026-12-10T15:00:02", "OK 1", ""),
                    ScriptExecResult("02_riesgo.txt", True, 0, 0.3, "2026-12-10T15:00:03", "OK 2", ""),
                ],
                was_stopped=False,
                final_status="available",
                success=True,
            )
        ],
    )
    arts = write_execution_artifacts(report, tmp_path / "runs" / "20261210_150000_multi1")
    html_txt = arts["report_html"].read_text(encoding="utf-8")
    assert "01_seguro.sql" in html_txt
    assert "02_riesgo.txt" in html_txt


def test_telegram_bot_security_and_endpoints(tmp_path: Path, monkeypatch) -> None:
    from dba_runner.telegram_bot import TelegramBotService, TelegramNotifier

    monkeypatch.setenv("DBA_DISABLE_TELEGRAM_POLLING", "1")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "dummy:token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "999999")

    # Unconfigured notifier skips cleanly
    empty_notifier = TelegramNotifier(token="CHANGE_ME", chat_id="CHANGE_ME")
    assert empty_notifier.is_configured() is False
    assert empty_notifier.send_message("hola")["skipped"] is True

    sent_messages: list[tuple[str, str]] = []
    edited_messages: list[str] = []

    monkeypatch.setattr(
        TelegramNotifier,
        "send_message",
        lambda self, text, reply_markup=None, parse_mode="HTML", chat_id=None: (
            sent_messages.append((str(chat_id or self.chat_id), text)) or {"ok": True}
        ),
    )
    monkeypatch.setattr(TelegramNotifier, "answer_callback_query", lambda self, qid, text="": None)
    monkeypatch.setattr(
        TelegramNotifier,
        "edit_message_text",
        lambda self, chat_id, msg_id, text, reply_markup=None, parse_mode="HTML": (
            edited_messages.append(text) or {"ok": True}
        ),
    )

    svc = TelegramBotService()
    svc._project_root = tmp_path

    # Unauthorized chat is strictly ignored
    svc.handle_update({"message": {"chat": {"id": 111111}, "text": "/ayuda"}})
    assert sent_messages == []

    # Authorized chat receives help menu
    svc.handle_update({"message": {"chat": {"id": 999999}, "text": "/ayuda"}})
    assert len(sent_messages) == 1
    assert "/estado" in sent_messages[0][1]

    # Request approval + reject flow
    req_dir = tmp_path / "requests" / "TG-1"
    req_dir.mkdir(parents=True)
    (req_dir / "s.sql").write_text("SELECT 1;", encoding="utf-8")
    (req_dir / "request.yaml").write_text(
        "ticket_id: TG-1\ndatabase: DbFondos\nenvironments: [prd]\nscript: s.sql\n",
        encoding="utf-8",
    )
    rec = svc.request_approval("requests/TG-1/request.yaml", "local_lab", True, None, False, tmp_path)
    assert rec["status"] == "pending"

    svc.handle_update(
        {
            "callback_query": {
                "id": "cb1",
                "data": f"reject:{rec['approval_id']}",
                "message": {"chat": {"id": 999999}, "message_id": 42},
            }
        }
    )
    assert svc.get_approval(rec["approval_id"])["status"] == "rejected"
    assert any("Cancelado" in m for m in edited_messages)

    client = TestClient(web.app)
    st_resp = client.get("/api/telegram/status")
    assert st_resp.status_code == 200
    t_resp = client.post("/api/telegram/test")
    assert t_resp.status_code == 200
    assert t_resp.json()["ok"] is True


def test_telegram_interactive_panels_and_progress(tmp_path: Path, monkeypatch) -> None:
    from dba_runner.telegram_bot import TelegramBotService, TelegramNotifier, progress_bar

    assert progress_bar(60, 10) == "▓▓▓▓▓▓░░░░ 60%"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "dummy:token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "999999")

    sent: list[tuple[str, Any]] = []
    edited: list[tuple[str, Any]] = []
    monkeypatch.setattr(
        TelegramNotifier,
        "send_message",
        lambda self, text, reply_markup=None, parse_mode="HTML", chat_id=None: (
            sent.append((text, reply_markup)) or {"ok": True, "result": {"message_id": 100}}
        ),
    )
    monkeypatch.setattr(
        TelegramNotifier,
        "edit_message_text",
        lambda self, chat_id, msg_id, text, reply_markup=None, parse_mode="HTML": (
            edited.append((text, reply_markup)) or {"ok": True}
        ),
    )
    monkeypatch.setattr(TelegramNotifier, "answer_callback_query", lambda self, qid, text="": None)

    svc = TelegramBotService()
    svc._project_root = tmp_path
    (tmp_path / "requests").mkdir(parents=True, exist_ok=True)
    (tmp_path / "runs").mkdir(parents=True, exist_ok=True)

    # Tap persistent reply button "📊 Panel DBA"
    svc.handle_update({"message": {"chat": {"id": 999999}, "text": "📊 Panel DBA"}})
    assert len(sent) == 1
    assert "DBA CONTROL CENTER" in sent[0][0]
    assert sent[0][1]["inline_keyboard"][0][0]["callback_data"] == "nav:estado"

    # Inline navigation to historial
    svc.handle_update(
        {
            "callback_query": {
                "id": "cb_nav",
                "data": "nav:historial",
                "message": {"chat": {"id": 999999}, "message_id": 100},
            }
        }
    )
    assert len(edited) == 1
    assert "HISTORIAL Y EVIDENCIAS" in edited[0][0]


def test_github_create_pr_and_pulls_endpoints(tmp_path: Path, monkeypatch) -> None:
    from dba_runner.telegram_bot import TelegramNotifier

    monkeypatch.setenv("DBA_DISABLE_TELEGRAM_POLLING", "1")
    monkeypatch.setattr(web, "PROJECT_ROOT", tmp_path)
    req_dir = tmp_path / "requests" / "PR-10"
    req_dir.mkdir(parents=True)
    (req_dir / "fix.sql").write_text("BEGIN TRAN; UPDATE dbo.T SET A=1 WHERE Id=1; COMMIT;", encoding="utf-8")
    (req_dir / "request.yaml").write_text(
        "ticket_id: PR-10\nticket_title: Demo PR\ndatabase: DbFondos\nenvironments: [prd]\nscript: fix.sql\n",
        encoding="utf-8",
    )

    captured_pr: dict = {}

    def fake_create_pr(self, ticket_id, request_dir, pr_title, pr_body, base_branch="main"):
        captured_pr["ticket_id"] = ticket_id
        captured_pr["pr_title"] = pr_title
        captured_pr["pr_body"] = pr_body
        return {
            "ok": True,
            "pr_number": 7,
            "pr_url": "https://github.com/org/repo/pull/7",
            "branch": "change/PR-10",
            "title": pr_title,
        }

    monkeypatch.setattr(web.GitHubActionsClient, "create_change_pr", fake_create_pr)
    monkeypatch.setattr(
        web.GitHubActionsClient,
        "list_pull_requests",
        lambda self, state="all", limit=10: {"ok": True, "pulls": [{"number": 7, "state": "open"}]},
    )
    monkeypatch.setattr(TelegramNotifier, "notify_pr_created", lambda *a, **kw: None)

    client = TestClient(web.app)
    resp = client.post("/api/github/create-pr", json={"request_path": "requests/PR-10/request.yaml"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["pr_number"] == 7
    assert "PR-10" in captured_pr["pr_body"]

    pulls = client.get("/api/github/pulls")
    assert pulls.status_code == 200
    assert pulls.json()["pulls"][0]["number"] == 7
