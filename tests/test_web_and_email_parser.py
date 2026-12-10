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
