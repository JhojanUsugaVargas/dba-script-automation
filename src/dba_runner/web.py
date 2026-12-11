"""FastAPI web portal for DBA Script Automation."""

from __future__ import annotations

import json
import os
import queue
import re
import tempfile
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any, Optional

import yaml
from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .cli import _validate_all_scripts, load_environments, load_request
from .email_parser import parse_request_email
from .github_client import GitHubActionsClient
from .live_runner import live_manager
from .sql_executor import run_sql_file, run_sql_query
from .telegram_bot import TelegramNotifier, telegram_service
from .validator import validate_sql_file

_PKG_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = Path(__file__).resolve().parents[2]

load_dotenv(PROJECT_ROOT / ".env")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if os.getenv("DBA_DISABLE_TELEGRAM_POLLING") != "1":
        telegram_service.start(PROJECT_ROOT)
    try:
        yield
    finally:
        telegram_service.stop()


app = FastAPI(title="DBA Script Automation — Control Center", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(_PKG_DIR / "static")), name="static")

_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _sanitize_segment(value: str, fallback: str = "item") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", value.strip()).strip("-.")
    if not cleaned or ".." in cleaned:
        return fallback
    return cleaned


def _validate_safe_segment(value: str, label: str = "identificador") -> str:
    if not value or ".." in value or not _SAFE_SEGMENT_RE.match(value):
        raise HTTPException(status_code=400, detail=f"{label} inválido.")
    return value


def _resolve_under_root(rel_path: str) -> Path:
    root = PROJECT_ROOT.resolve()
    target = (root / rel_path).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Ruta fuera del proyecto.") from exc
    return target


class ParseEmailBody(BaseModel):
    raw_text: str


class RunJobBody(BaseModel):
    request_path: str
    profile: str = "local_lab"
    dry_run: bool = False
    run_at: Optional[str] = None
    allow_risky: bool = False


class GitHubDispatchBody(BaseModel):
    request_path: str
    profile: str = "local_lab"
    dry_run: bool = True
    run_at: str = ""
    ref: str = "main"


class CreatePrBody(BaseModel):
    request_path: str
    base_branch: str = "main"


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    html = (_PKG_DIR / "templates" / "ui.html").read_text(encoding="utf-8")
    return HTMLResponse(content=html)


@app.get("/api/health")
def health() -> dict[str, Any]:
    load_dotenv(PROJECT_ROOT / ".env")
    cfg_path = PROJECT_ROOT / "config" / "environments.yaml"
    profiles: list[str] = []
    if cfg_path.exists():
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        profiles = list((raw.get("profiles") or {}).keys())
    return {
        "status": "ok",
        "project_root": str(PROJECT_ROOT),
        "profiles": profiles,
        "sql_server": os.getenv("LOCAL_SQL_SERVER", ""),
        "default_backup_dir": os.getenv("LOCAL_BACKUP_DIR", r"C:\SQL Server\Backup"),
    }


@app.get("/api/databases")
def api_list_databases() -> dict[str, Any]:
    """List online user databases from the configured local SQL Server instance."""
    load_dotenv(PROJECT_ROOT / ".env", override=True)
    server = os.getenv("LOCAL_SQL_SERVER", "").strip()
    user = os.getenv("LOCAL_SQL_USER", "").strip()
    password = os.getenv("LOCAL_SQL_PASSWORD", "")
    default_backup_dir = os.getenv("LOCAL_BACKUP_DIR", r"C:\SQL Server\Backup").strip()

    if not server or not user or not password:
        return {
            "ok": False,
            "server": server,
            "default_backup_dir": default_backup_dir,
            "databases": [],
            "error": "Faltan credenciales locales en .env.",
        }

    try:
        rc, stdout, stderr = run_sql_query(
            server=server,
            database="master",
            user=user,
            password=password,
            query=(
                "SET NOCOUNT ON; "
                "SELECT name FROM sys.databases "
                "WHERE database_id > 4 AND state_desc = 'ONLINE' "
                "ORDER BY name;"
            ),
            timeout_seconds=10,
        )
        if rc != 0:
            return {
                "ok": False,
                "server": server,
                "default_backup_dir": default_backup_dir,
                "databases": [],
                "error": (stderr or stdout or "No se pudo consultar sys.databases").strip(),
            }
        dbs = [
            ln.strip()
            for ln in stdout.splitlines()
            if ln.strip() and not ln.strip().startswith("---") and ln.strip().lower() != "name"
        ]
        return {
            "ok": True,
            "server": server,
            "default_backup_dir": default_backup_dir,
            "databases": dbs,
        }
    except Exception as exc:
        return {
            "ok": False,
            "server": server,
            "default_backup_dir": default_backup_dir,
            "databases": [],
            "error": str(exc),
        }


@app.post("/api/parse-email")
def api_parse_email(body: ParseEmailBody) -> dict[str, Any]:
    return parse_request_email(body.raw_text)


def _sanitize_script_filename(raw_name: str, fallback: str = "script.sql") -> str:
    base = Path(raw_name).name
    safe = _sanitize_segment(base, fallback=fallback)
    low = safe.lower()
    if not (low.endswith(".sql") or low.endswith(".txt")):
        safe = f"{safe}.sql"
    return safe


def _validate_script_items(items: list[tuple[str, str]], target_database: str) -> dict[str, Any]:
    all_findings: list[dict[str, Any]] = []
    per_file: list[dict[str, Any]] = []
    multi = len(items) > 1

    for name, content in items:
        tmp_path: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".sql", encoding="utf-8", delete=False
            ) as tmp:
                tmp.write(content)
                tmp_path = Path(tmp.name)
            findings = validate_sql_file(tmp_path, target_database)
        finally:
            if tmp_path and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)

        f_errs = sum(1 for f in findings if f.severity == "ERROR")
        f_warns = sum(1 for f in findings if f.severity == "WARNING")
        per_file.append({"name": name, "errors": f_errs, "warnings": f_warns})

        for f in findings:
            msg = f"[{name}] {f.message}" if multi else f.message
            all_findings.append(
                {
                    "severity": f.severity,
                    "rule": f.rule,
                    "line": f.line,
                    "message": msg,
                    "script_name": name,
                }
            )

    errors = sum(1 for f in all_findings if f["severity"] == "ERROR")
    warnings = sum(1 for f in all_findings if f["severity"] == "WARNING")
    return {
        "filename": items[0][0] if items else "script.sql",
        "filenames": [n for n, _ in items],
        "ok": errors == 0,
        "errors": errors,
        "warnings": warnings,
        "findings": all_findings,
        "per_file": per_file,
        "preview": items[0][1] if items else "",
    }


@app.post("/api/validate-sql")
async def api_validate_sql(
    target_database: str = Form("DbFondos"),
    scripts_json: Optional[str] = Form(None),
    sql_content: Optional[str] = Form(None),
    sql_file: Optional[UploadFile] = File(None),
) -> dict[str, Any]:
    items: list[tuple[str, str]] = []
    if scripts_json:
        try:
            parsed = json.loads(scripts_json)
            if not isinstance(parsed, list) or not parsed:
                raise ValueError("scripts_json debe ser una lista no vacía.")
            for idx, entry in enumerate(parsed):
                name = str(entry.get("name") or f"script_{idx + 1}.sql")
                content = str(entry.get("content") or "")
                items.append((name, content))
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"scripts_json inválido: {exc}") from exc
    elif sql_file is not None:
        raw_bytes = await sql_file.read()
        items.append((sql_file.filename or "script.sql", raw_bytes.decode("utf-8-sig", errors="replace")))
    elif sql_content is not None:
        items.append(("script.sql", sql_content))
    else:
        raise HTTPException(status_code=400, detail="Debes adjuntar al menos un archivo .sql o contenido SQL.")

    return _validate_script_items(items, target_database)


@app.get("/api/requests")
def api_list_requests() -> dict[str, Any]:
    req_root = PROJECT_ROOT / "requests"
    items: list[dict[str, Any]] = []
    if req_root.exists():
        for req_file in sorted(req_root.glob("*/request.yaml")):
            try:
                spec = load_request(req_file)
                findings = _validate_all_scripts(spec)
                errors = sum(1 for f in findings if f.severity == "ERROR")
                warnings = sum(1 for f in findings if f.severity == "WARNING")
                sql_preview = (
                    spec.script_path.read_text(encoding="utf-8-sig", errors="replace")
                    if spec.script_path.exists()
                    else ""
                )
                rel = req_file.relative_to(PROJECT_ROOT).as_posix()
                script_names = [p.name for p in spec.script_paths]
                items.append(
                    {
                        "request_path": rel,
                        "folder": req_file.parent.name,
                        "ticket_id": spec.ticket_id,
                        "ticket_title": spec.ticket_title,
                        "account": spec.account,
                        "database": spec.database,
                        "environments": spec.environments,
                        "script_name": spec.script_path.name,
                        "script_names": script_names,
                        "script_count": len(script_names),
                        "scheduled_time": spec.scheduled_time or "",
                        "errors": errors,
                        "warnings": warnings,
                        "allow_risky_sql": spec.allow_risky_sql,
                        "findings": [asdict(f) for f in findings],
                        "sql_preview": sql_preview,
                    }
                )
            except Exception as exc:
                items.append(
                    {
                        "request_path": req_file.relative_to(PROJECT_ROOT).as_posix(),
                        "folder": req_file.parent.name,
                        "ticket_id": req_file.parent.name,
                        "error": str(exc),
                    }
                )
    return {"requests": items}


@app.post("/api/requests/upload")
async def api_upload_request(
    ticket_id: str = Form(...),
    ticket_title: str = Form(""),
    account: str = Form(""),
    database: str = Form("DbFondos"),
    environments: str = Form("prd,uat"),
    modification_type: str = Form("Actualización de información en una tabla"),
    scheduled_time: str = Form(""),
    backup_dir: str = Form(""),
    requester_name: str = Form(""),
    requester_email: str = Form(""),
    cc_emails: str = Form(""),
    email_subject: str = Form(""),
    allow_risky_sql: bool = Form(False),
    scripts_json: Optional[str] = Form(None),
    script_name: str = Form("script.sql"),
    sql_content: Optional[str] = Form(None),
    sql_file: Optional[UploadFile] = File(None),
    sql_files: Optional[list[UploadFile]] = File(None),
) -> dict[str, Any]:
    if ".." in ticket_id or "/" in ticket_id or "\\" in ticket_id:
        raise HTTPException(status_code=400, detail="ticket_id contiene caracteres no permitidos.")

    safe_ticket = _sanitize_segment(ticket_id, fallback="REQ")
    req_dir = PROJECT_ROOT / "requests" / safe_ticket
    req_dir.mkdir(parents=True, exist_ok=True)

    raw_items: list[tuple[str, str]] = []
    if scripts_json:
        try:
            parsed = json.loads(scripts_json)
            if not isinstance(parsed, list) or not parsed:
                raise ValueError("scripts_json vacío.")
            for idx, entry in enumerate(parsed):
                name = str(entry.get("name") or f"script_{idx + 1}.sql")
                content = str(entry.get("content") or "")
                if content.strip():
                    raw_items.append((name, content))
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"scripts_json inválido: {exc}") from exc
    elif sql_files:
        for uf in sql_files:
            if uf.filename:
                raw_bytes = await uf.read()
                raw_items.append((uf.filename, raw_bytes.decode("utf-8-sig", errors="replace")))
    elif sql_file is not None and sql_file.filename:
        raw_bytes = await sql_file.read()
        raw_items.append((sql_file.filename, raw_bytes.decode("utf-8-sig", errors="replace")))
    elif sql_content is not None and sql_content.strip():
        raw_items.append((script_name, sql_content))

    if not raw_items:
        raise HTTPException(status_code=400, detail="Debes adjuntar al menos un archivo .sql/.txt o pegar contenido SQL.")

    saved_names: list[str] = []
    used_names: set[str] = set()
    for idx, (raw_name, content) in enumerate(raw_items):
        candidate = _sanitize_script_filename(raw_name, fallback=f"script_{idx + 1}.sql")
        if candidate in used_names:
            stem = Path(candidate).stem
            suffix = Path(candidate).suffix
            candidate = f"{stem}_{idx + 1}{suffix}"
        used_names.add(candidate)
        (req_dir / candidate).write_text(content, encoding="utf-8")
        saved_names.append(candidate)

    env_list = [e.strip().lower() for e in environments.split(",") if e.strip()]
    if not env_list:
        env_list = ["prd", "uat"]

    cc_list = [c.strip() for c in cc_emails.split(",") if c.strip()]

    request_data = {
        "ticket_id": ticket_id.strip(),
        "ticket_title": ticket_title.strip(),
        "account": account.strip(),
        "ar_ticket": "N/A",
        "requester_name": requester_name.strip(),
        "requester_email": requester_email.strip(),
        "cc_emails": cc_list,
        "modification_type": modification_type.strip(),
        "database": database.strip(),
        "environments": env_list,
        "script": saved_names[0],
        "scripts": saved_names,
        "scheduled_time": scheduled_time.strip() or None,
        "backup_dir": backup_dir.strip() or None,
        "allow_risky_sql": bool(allow_risky_sql),
        "email_subject": email_subject.strip()
        or f"Ejecutar script {ticket_id.strip()} ({database.strip()})",
    }
    req_yaml_path = req_dir / "request.yaml"
    req_yaml_path.write_text(
        yaml.safe_dump(request_data, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )

    spec = load_request(req_yaml_path)
    findings = _validate_all_scripts(spec)
    errors = sum(1 for f in findings if f.severity == "ERROR")
    warnings = sum(1 for f in findings if f.severity == "WARNING")

    return {
        "ok": True,
        "request_path": req_yaml_path.relative_to(PROJECT_ROOT).as_posix(),
        "script_name": saved_names[0],
        "script_names": saved_names,
        "errors": errors,
        "warnings": warnings,
        "findings": [asdict(f) for f in findings],
    }


@app.post("/api/lab/init")
def api_init_lab() -> dict[str, Any]:
    load_dotenv(PROJECT_ROOT / ".env")
    cfg_path = PROJECT_ROOT / "config" / "environments.yaml"
    envs = load_environments(cfg_path, "local_lab")
    first_env = next(iter(envs.values()))
    user = os.getenv(first_env.user_env, "").strip()
    password = os.getenv(first_env.password_env, "")
    if not user or not password:
        raise HTTPException(status_code=500, detail="Faltan credenciales locales en .env.")

    setup_script = PROJECT_ROOT / "scripts" / "setup_local_lab.sql"
    res = run_sql_file(
        server=first_env.server,
        database="master",
        user=user,
        password=password,
        script_path=setup_script,
    )
    if not res.success:
        raise HTTPException(status_code=500, detail=res.error_text or "Error reiniciando laboratorio.")
    return {"ok": True, "output": res.output_text}


@app.post("/api/jobs/run")
def api_start_job(body: RunJobBody) -> dict[str, Any]:
    req_path = _resolve_under_root(body.request_path)
    if not req_path.exists():
        raise HTTPException(status_code=404, detail="Archivo request.yaml no encontrado.")
    cfg_path = PROJECT_ROOT / "config" / "environments.yaml"
    try:
        job = live_manager.start_job(
            request_path=req_path,
            config_path=cfg_path,
            profile=body.profile,
            dry_run=body.dry_run,
            run_at=body.run_at.strip() if body.run_at else None,
            allow_risky=body.allow_risky,
            output_base=PROJECT_ROOT / "runs",
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"job_id": job.job_id, "snapshot": job.to_snapshot()}


@app.get("/api/jobs")
def api_list_jobs() -> dict[str, Any]:
    return {"jobs": live_manager.list_jobs()}


@app.get("/api/jobs/{job_id}")
def api_get_job(job_id: str) -> dict[str, Any]:
    _validate_safe_segment(job_id, "job_id")
    job = live_manager.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job no encontrado.")
    return job.to_snapshot()


@app.get("/api/jobs/{job_id}/stream")
async def api_stream_job(job_id: str, request: Request) -> StreamingResponse:
    _validate_safe_segment(job_id, "job_id")
    job = live_manager.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job no encontrado.")

    q = live_manager.subscribe(job_id)

    def event_generator():
        try:
            while True:
                try:
                    msg = q.get(timeout=15)
                    yield msg
                    if msg.startswith("event: done"):
                        break
                except queue.Empty:
                    yield ": keepalive\n\n"
                    current = live_manager.get_job(job_id)
                    if current and current.status in ("success", "failed"):
                        yield f"event: done\ndata: {json.dumps(current.to_snapshot(), ensure_ascii=False)}\n\n"
                        break
        finally:
            live_manager.unsubscribe(job_id, q)

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@app.get("/api/runs")
def api_list_runs() -> dict[str, Any]:
    runs_dir = PROJECT_ROOT / "runs"
    items: list[dict[str, Any]] = []
    if runs_dir.exists():
        for audit_file in sorted(runs_dir.glob("*/audit.json"), reverse=True):
            try:
                data = json.loads(audit_file.read_text(encoding="utf-8"))
                run_id = data.get("run_id") or audit_file.parent.name
                req = data.get("request") or {}
                items.append(
                    {
                        "run_id": run_id,
                        "ticket_id": req.get("ticket_id", ""),
                        "ticket_title": req.get("ticket_title", ""),
                        "profile": data.get("profile", ""),
                        "dry_run": bool(data.get("dry_run", False)),
                        "overall_success": bool(data.get("overall_success", False)),
                        "started_at": data.get("started_at", ""),
                        "finished_at": data.get("finished_at", ""),
                        "environments": req.get("environments", []),
                        "script_name": Path(req.get("script_path", "")).name,
                        "report_url": f"/api/runs/{run_id}/report",
                        "eml_url": f"/api/runs/{run_id}/eml",
                        "audit_url": f"/api/runs/{run_id}/audit",
                    }
                )
            except Exception:
                continue
    return {"runs": items}


@app.get("/api/runs/{run_id}/report", response_class=HTMLResponse)
def api_get_run_report(run_id: str) -> HTMLResponse:
    safe_id = _validate_safe_segment(run_id, "run_id")
    report_path = PROJECT_ROOT / "runs" / safe_id / "report.html"
    if not report_path.exists():
        raise HTTPException(status_code=404, detail="Reporte no encontrado.")
    return HTMLResponse(content=report_path.read_text(encoding="utf-8"))


@app.get("/api/runs/{run_id}/eml")
def api_get_run_eml(run_id: str) -> FileResponse:
    safe_id = _validate_safe_segment(run_id, "run_id")
    eml_path = PROJECT_ROOT / "runs" / safe_id / "reply_draft.eml"
    if not eml_path.exists():
        raise HTTPException(status_code=404, detail="Borrador .eml no encontrado.")
    return FileResponse(
        path=str(eml_path),
        media_type="message/rfc822",
        filename=f"reply_draft_{safe_id}.eml",
    )


@app.get("/api/runs/{run_id}/audit")
def api_get_run_audit(run_id: str) -> JSONResponse:
    safe_id = _validate_safe_segment(run_id, "run_id")
    audit_path = PROJECT_ROOT / "runs" / safe_id / "audit.json"
    if not audit_path.exists():
        raise HTTPException(status_code=404, detail="Auditoría no encontrada.")
    return JSONResponse(content=json.loads(audit_path.read_text(encoding="utf-8")))


@app.get("/api/github/status")
def api_github_status() -> dict[str, Any]:
    load_dotenv(PROJECT_ROOT / ".env", override=True)
    return GitHubActionsClient().get_status()


@app.get("/api/github/runs")
def api_github_runs(limit: int = 15) -> dict[str, Any]:
    load_dotenv(PROJECT_ROOT / ".env", override=True)
    return GitHubActionsClient().list_workflow_runs(limit=limit)


@app.get("/api/github/runs/{run_id}/jobs")
def api_github_run_jobs(run_id: int) -> dict[str, Any]:
    load_dotenv(PROJECT_ROOT / ".env", override=True)
    client = GitHubActionsClient()
    jobs_res = client.get_run_jobs(run_id)
    art_res = client.get_run_artifacts(run_id)
    return {
        "ok": jobs_res.get("ok", False),
        "error": jobs_res.get("error"),
        "jobs": jobs_res.get("jobs", []),
        "artifacts": art_res.get("artifacts", []),
    }


@app.get("/api/github/jobs/{job_id}/logs")
def api_github_job_logs(job_id: int) -> dict[str, Any]:
    load_dotenv(PROJECT_ROOT / ".env", override=True)
    return GitHubActionsClient().get_job_logs(job_id)


@app.get("/api/github/artifacts/{artifact_id}/download")
def api_github_download_artifact(artifact_id: int) -> Response:
    load_dotenv(PROJECT_ROOT / ".env", override=True)
    ok, payload = GitHubActionsClient().download_artifact_zip(artifact_id)
    if not ok or not isinstance(payload, bytes):
        raise HTTPException(status_code=404, detail=str(payload))
    return Response(
        content=payload,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="artifact_{artifact_id}.zip"'},
    )


@app.get("/api/github/pulls")
def api_github_pulls(state: str = "all", limit: int = 10) -> dict[str, Any]:
    load_dotenv(PROJECT_ROOT / ".env", override=True)
    return GitHubActionsClient().list_pull_requests(state=state, limit=limit)


@app.post("/api/github/create-pr")
def api_github_create_pr(body: CreatePrBody) -> dict[str, Any]:
    load_dotenv(PROJECT_ROOT / ".env", override=True)
    req_path = _resolve_under_root(body.request_path)
    if not req_path.exists():
        raise HTTPException(status_code=404, detail="Archivo request.yaml no encontrado.")

    spec = load_request(req_path)
    findings = _validate_all_scripts(spec)
    errors = sum(1 for f in findings if f.severity == "ERROR")
    warnings = sum(1 for f in findings if f.severity == "WARNING")
    scripts_list = ", ".join(p.name for p in spec.script_paths)

    if errors == 0 and warnings == 0:
        val_summary = "🟢 Sin hallazgos de seguridad."
    elif errors > 0 and spec.allow_risky_sql:
        val_summary = f"🟡 {errors} alerta(s), {warnings} advertencia(s) — **Aprobado explícitamente por DBA (`allow_risky_sql: true`)**."
    else:
        val_summary = f"🟠 {errors} error(es), {warnings} advertencia(s)."

    pr_title = f"feat({spec.ticket_id}): {spec.ticket_title or scripts_list}"
    findings_md = "\n".join(
        f"- **[{f.severity}]** `{f.rule}` (línea {f.line}): {f.message}"
        for f in findings[:15]
    )
    pr_body = (
        f"## Requerimiento DBA — `{spec.ticket_id}`\n\n"
        f"| Campo | Valor |\n|---|---|\n"
        f"| **Ticket** | `{spec.ticket_id}` |\n"
        f"| **Cuenta** | {spec.account or 'N/A'} |\n"
        f"| **Base de datos** | `{spec.database}` |\n"
        f"| **Ambientes** | `{', '.join(spec.environments)}` |\n"
        f"| **Destino backup** | `{spec.backup_dir or 'Por defecto'}` |\n"
        f"| **Hora programada** | `{spec.scheduled_time or 'Inmediata'}` |\n"
        f"| **Solicitante** | {spec.requester_name or 'N/A'} |\n"
        f"| **Scripts (en orden)** | `{scripts_list}` |\n\n"
        f"### Validación Estática SQL\n{val_summary}\n"
        + (f"\n{findings_md}\n" if findings_md else "")
        + "\n> Al hacer **Merge** a `main`, el workflow `Execute DBA SQL Request` ejecutará el cambio bajo aprobación en `production-approval`."
    )

    res = GitHubActionsClient().create_change_pr(
        ticket_id=spec.ticket_id,
        request_dir=req_path.parent,
        pr_title=pr_title,
        pr_body=pr_body,
        base_branch=body.base_branch,
    )
    if res.get("ok"):
        TelegramNotifier().notify_pr_created(
            ticket_id=spec.ticket_id,
            pr_number=res["pr_number"],
            pr_url=res["pr_url"],
            branch=res["branch"],
            database=spec.database,
            script_names=[p.name for p in spec.script_paths],
        )
    return res


@app.post("/api/github/dispatch")
def api_github_dispatch(body: GitHubDispatchBody) -> dict[str, Any]:
    load_dotenv(PROJECT_ROOT / ".env", override=True)
    return GitHubActionsClient().dispatch_execute_workflow(
        request_path=body.request_path,
        profile=body.profile,
        dry_run=body.dry_run,
        run_at=body.run_at,
        ref=body.ref,
    )


@app.get("/api/metrics")
def api_metrics() -> dict[str, Any]:
    """Compute real operational metrics from requests/ and runs/."""
    req_root = PROJECT_ROOT / "requests"
    total_requests = 0
    valid_requests = 0
    if req_root.exists():
        for req_file in sorted(req_root.glob("*/request.yaml")):
            total_requests += 1
            try:
                spec = load_request(req_file)
                findings = _validate_all_scripts(spec)
                if not any(f.severity == "ERROR" for f in findings):
                    valid_requests += 1
            except Exception:
                pass

    clean_sql_pct = round((valid_requests / total_requests) * 100) if total_requests else 100

    runs_dir = PROJECT_ROOT / "runs"
    total_runs = 0
    successful_runs = 0
    failed_runs = 0
    total_backups = 0
    successful_backups = 0
    total_scripts = 0
    eml_count = 0
    prd_tasks = 0
    uat_tasks = 0
    backup_durations: list[float] = []
    script_durations: list[float] = []
    recent_series: list[dict[str, Any]] = []

    if runs_dir.exists():
        audit_files = sorted(runs_dir.glob("*/audit.json"))
        for audit_file in audit_files:
            try:
                data = json.loads(audit_file.read_text(encoding="utf-8"))
            except Exception:
                continue

            total_runs += 1
            ok = bool(data.get("overall_success", False))
            if ok:
                successful_runs += 1
            else:
                failed_runs += 1

            run_dir = audit_file.parent
            if (run_dir / "reply_draft.eml").exists():
                eml_count += 1

            run_backup_s = 0.0
            run_script_s = 0.0
            env_results = data.get("env_results") or []
            for er in env_results:
                env_key = str(er.get("env_key", "")).lower()
                bkp = er.get("backup")
                if bkp:
                    total_backups += 1
                    if bkp.get("lifecycle") == "SUCCESS":
                        successful_backups += 1
                    dur = float(bkp.get("duration_seconds") or 0.0)
                    backup_durations.append(dur)
                    run_backup_s += dur
                    if env_key == "prd":
                        prd_tasks += 1
                    elif env_key == "uat":
                        uat_tasks += 1

                exec_items = er.get("script_execs") or ([er["script_exec"]] if er.get("script_exec") else [])
                for se in exec_items:
                    total_scripts += 1
                    dur_s = float(se.get("duration_seconds") or 0.0)
                    script_durations.append(dur_s)
                    run_script_s += dur_s
                    if env_key == "prd":
                        prd_tasks += 1
                    elif env_key == "uat":
                        uat_tasks += 1

            req = data.get("request") or {}
            recent_series.append(
                {
                    "run_id": data.get("run_id") or run_dir.name,
                    "ticket_id": req.get("ticket_id", ""),
                    "success": ok,
                    "backup_seconds": round(run_backup_s, 2),
                    "script_seconds": round(run_script_s, 2),
                    "total_seconds": round(run_backup_s + run_script_s, 2),
                    "env_count": len(env_results),
                    "started_at": data.get("started_at", ""),
                }
            )

    recent_series = recent_series[-10:]
    success_rate_pct = round((successful_runs / total_runs) * 100) if total_runs else 0
    backup_success_pct = round((successful_backups / total_backups) * 100) if total_backups else 0
    eml_coverage_pct = round((eml_count / total_runs) * 100) if total_runs else 0
    avg_backup_seconds = round(sum(backup_durations) / len(backup_durations), 2) if backup_durations else 0.0
    avg_script_seconds = round(sum(script_durations) / len(script_durations), 2) if script_durations else 0.0

    return {
        "total_requests": total_requests,
        "valid_requests": valid_requests,
        "clean_sql_pct": clean_sql_pct,
        "total_runs": total_runs,
        "successful_runs": successful_runs,
        "failed_runs": failed_runs,
        "success_rate_pct": success_rate_pct,
        "total_backups": total_backups,
        "successful_backups": successful_backups,
        "backup_success_pct": backup_success_pct,
        "total_scripts": total_scripts,
        "total_tasks_executed": total_backups + total_scripts,
        "prd_tasks": prd_tasks,
        "uat_tasks": uat_tasks,
        "eml_coverage_pct": eml_coverage_pct,
        "avg_backup_seconds": avg_backup_seconds,
        "avg_script_seconds": avg_script_seconds,
        "recent_series": recent_series,
    }


@app.get("/api/telegram/status")
def api_telegram_status() -> dict[str, Any]:
    load_dotenv(PROJECT_ROOT / ".env", override=True)
    return telegram_service.get_status()


@app.post("/api/telegram/test")
def api_telegram_test() -> dict[str, Any]:
    load_dotenv(PROJECT_ROOT / ".env", override=True)
    notifier = TelegramNotifier()
    if not notifier.is_configured():
        return {"ok": False, "error": "Telegram no configurado en .env."}
    telegram_service._project_root = PROJECT_ROOT
    resp = telegram_service.send_panel_welcome()
    if not resp.get("ok"):
        return {"ok": False, "error": resp.get("description") or resp.get("error") or "Error enviando mensaje"}
    return {"ok": True, "message": "Panel interactivo enviado a tu Telegram."}


@app.post("/api/telegram/request-approval")
def api_telegram_request_approval(body: RunJobBody) -> dict[str, Any]:
    load_dotenv(PROJECT_ROOT / ".env", override=True)
    _resolve_under_root(body.request_path)
    try:
        rec = telegram_service.request_approval(
            request_path=body.request_path,
            profile=body.profile,
            dry_run=body.dry_run,
            run_at=body.run_at.strip() if body.run_at else None,
            allow_risky=body.allow_risky,
            project_root=PROJECT_ROOT,
        )
        return {"ok": True, **rec}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/telegram/approvals/{approval_id}")
def api_telegram_get_approval(approval_id: str) -> dict[str, Any]:
    _validate_safe_segment(approval_id, "approval_id")
    rec = telegram_service.get_approval(approval_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Solicitud de aprobación no encontrada.")
    return rec
