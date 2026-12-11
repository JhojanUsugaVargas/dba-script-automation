"""Thread-safe background job runner with live SSE step & log streaming."""

from __future__ import annotations

import json
import queue
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from dotenv import load_dotenv

from .cli import _validate_all_scripts, load_environments, load_request, resolve_env_for_request
from .models import (
    BackupResult,
    EnvironmentRunResult,
    ExecutionReport,
    ScriptExecResult,
    TargetEnvConfig,
)
from .providers import build_provider
from .reporter import write_execution_artifacts
from .scheduler import parse_target_time
from .telegram_bot import TelegramNotifier
from .validator import validate_sql_file


@dataclass
class StepState:
    id: str
    title: str
    status: str = "pending"  # pending | running | done | failed | skipped
    detail: str = ""
    started_at: Optional[str] = None
    finished_at: Optional[str] = None


@dataclass
class RunJob:
    job_id: str
    run_id: str
    ticket_id: str
    profile: str
    dry_run: bool
    status: str = "running"  # running | success | failed
    created_at: str = ""
    finished_at: Optional[str] = None
    steps: list[StepState] = field(default_factory=list)
    logs: list[str] = field(default_factory=list)
    artifacts: dict[str, str] = field(default_factory=dict)
    error_message: Optional[str] = None

    def to_snapshot(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "run_id": self.run_id,
            "ticket_id": self.ticket_id,
            "profile": self.profile,
            "dry_run": self.dry_run,
            "status": self.status,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "steps": [asdict(s) for s in self.steps],
            "logs": list(self.logs),
            "artifacts": dict(self.artifacts),
            "error_message": self.error_message,
        }


class LiveRunManager:
    """Manages active & recent live runs and broadcasts SSE updates."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, RunJob] = {}
        self._subscribers: dict[str, list[queue.Queue[str]]] = {}

    def get_job(self, job_id: str) -> Optional[RunJob]:
        with self._lock:
            return self._jobs.get(job_id)

    def list_jobs(self) -> list[dict[str, Any]]:
        with self._lock:
            jobs = list(self._jobs.values())
        jobs.sort(key=lambda j: j.created_at, reverse=True)
        return [j.to_snapshot() for j in jobs[:25]]

    def subscribe(self, job_id: str) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue()
        with self._lock:
            self._subscribers.setdefault(job_id, []).append(q)
            job = self._jobs.get(job_id)
        if job:
            q.put(self._format_sse("snapshot", job.to_snapshot()))
        return q

    def unsubscribe(self, job_id: str, q: queue.Queue[str]) -> None:
        with self._lock:
            subs = self._subscribers.get(job_id, [])
            if q in subs:
                subs.remove(q)

    @staticmethod
    def _format_sse(event_name: str, payload: Any) -> str:
        return f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

    def _broadcast(self, job_id: str, event_name: str, payload: Any) -> None:
        msg = self._format_sse(event_name, payload)
        with self._lock:
            subs = list(self._subscribers.get(job_id, []))
        for q in subs:
            q.put(msg)

    def _append_log(self, job: RunJob, message: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        line = f"[{ts}] {message}"
        with self._lock:
            job.logs.append(line)
        self._broadcast(job.job_id, "log", {"line": line})

    def _set_step(
        self, job: RunJob, step_id: str, status: str, detail: str = ""
    ) -> None:
        now = datetime.now().strftime("%H:%M:%S")
        step_dict: Optional[dict[str, Any]] = None
        with self._lock:
            for s in job.steps:
                if s.id == step_id:
                    s.status = status
                    if detail:
                        s.detail = detail
                    if status == "running" and not s.started_at:
                        s.started_at = now
                    if status in ("done", "failed", "skipped"):
                        s.finished_at = now
                    step_dict = asdict(s)
                    break
        if step_dict:
            self._broadcast(job.job_id, "step", step_dict)

    def start_job(
        self,
        request_path: Path,
        config_path: Path,
        profile: str,
        dry_run: bool,
        run_at: Optional[str],
        allow_risky: bool,
        output_base: Path,
    ) -> RunJob:
        load_dotenv()
        req = load_request(request_path)
        envs = load_environments(config_path, profile)

        for env_key in req.environments:
            if env_key not in envs:
                raise KeyError(f"Ambiente '{env_key}' no existe en perfil '{profile}'.")

        run_id = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        job_id = run_id

        steps = [StepState(id="validate", title="Validación estática SQL")]
        if run_at and not dry_run:
            steps.append(StepState(id="schedule", title=f"Esperar ventana ({run_at})"))
        for env_key in req.environments:
            cfg = resolve_env_for_request(envs[env_key], req)
            steps.append(StepState(id=f"{env_key}_start", title=f"Encender / Estado ({cfg.display_name})"))
            steps.append(StepState(id=f"{env_key}_backup", title=f"Backup previo ({cfg.database})"))
            total_scripts = len(req.script_paths)
            for idx, sp in enumerate(req.script_paths):
                prefix = f"{idx + 1}/{total_scripts}: " if total_scripts > 1 else ""
                steps.append(
                    StepState(
                        id=f"{env_key}_script_{idx}",
                        title=f"Ejecutar {prefix}{sp.name} ({cfg.display_name})",
                    )
                )
            steps.append(StepState(id=f"{env_key}_stop", title=f"Detener RDS ({cfg.display_name})"))
        steps.append(StepState(id="report", title="Generar reporte HTML y borrador .eml"))

        job = RunJob(
            job_id=job_id,
            run_id=run_id,
            ticket_id=req.ticket_id,
            profile=profile,
            dry_run=dry_run,
            status="running",
            created_at=datetime.now().astimezone().isoformat(timespec="seconds"),
            steps=steps,
        )
        with self._lock:
            self._jobs[job_id] = job

        thread = threading.Thread(
            target=self._execute_job,
            args=(job, req, envs, dry_run, run_at, allow_risky, output_base),
            daemon=True,
        )
        thread.start()
        return job

    def _execute_job(
        self,
        job: RunJob,
        req: Any,
        envs: dict[str, TargetEnvConfig],
        dry_run: bool,
        run_at: Optional[str],
        allow_risky: bool,
        output_base: Path,
    ) -> None:
        started_at = datetime.now().astimezone().isoformat(timespec="seconds")
        findings = []
        env_results: list[EnvironmentRunResult] = []
        overall_success = True
        notifier = TelegramNotifier()
        notifier.notify_run_started(
            ticket_id=req.ticket_id,
            database=req.database,
            environments=req.environments,
            script_names=[p.name for p in req.script_paths],
            profile=job.profile,
            dry_run=dry_run,
            source="Portal Web",
        )

        try:
            # 1. Validate SQL
            self._set_step(job, "validate", "running")
            names_str = ", ".join(p.name for p in req.script_paths)
            self._append_log(job, f"Validando {len(req.script_paths)} script(s) [{names_str}] para ticket {req.ticket_id}...")
            findings = _validate_all_scripts(req)
            blocking = [f for f in findings if f.severity == "ERROR"]
            for f in findings:
                self._append_log(job, f"  [{f.severity}] {f.rule} (línea {f.line}): {f.message}")

            if blocking and not (allow_risky or req.allow_risky_sql):
                self._set_step(job, "validate", "failed", f"{len(blocking)} alerta(s) sin aprobación")
                raise RuntimeError(f"Validación SQL requiere aprobación DBA por {len(blocking)} alerta(s).")
            if blocking:
                self._append_log(job, f"[APROBADO POR DBA] Continuando con {len(blocking)} alerta(s) de alto riesgo.")
                self._set_step(job, "validate", "done", f"Aprobado por DBA ({len(blocking)} alerta(s))")
            else:
                self._set_step(job, "validate", "done", "Sin errores bloqueantes")

            # 2. Optional scheduled wait
            if run_at and not dry_run:
                self._set_step(job, "schedule", "running")
                target = parse_target_time(run_at)
                self._append_log(job, f"Esperando ventana programada: {target.strftime('%Y-%m-%d %H:%M:%S')}")
                while True:
                    remaining = (target - datetime.now().astimezone()).total_seconds()
                    if remaining <= 0:
                        break
                    time.sleep(min(15.0, max(1.0, remaining)))
                self._set_step(job, "schedule", "done", f"Alcanzada {run_at}")

            # 3. Environments loop
            for env_key in req.environments:
                env_cfg = resolve_env_for_request(envs[env_key], req)
                res = self._run_env_with_steps(job, env_cfg, req, dry_run)
                env_results.append(res)
                if not res.success:
                    overall_success = False
                    self._append_log(job, f"Deteniendo pipeline por error en {env_cfg.display_name}.")
                    break

        except Exception as exc:
            overall_success = False
            job.error_message = str(exc)
            self._append_log(job, f"ERROR: {exc}")

        finally:
            # Mark any remaining pending steps as skipped
            with self._lock:
                for s in job.steps:
                    if s.id != "report" and s.status == "pending":
                        s.status = "skipped"

            self._set_step(job, "report", "running")
            finished_at = datetime.now().astimezone().isoformat(timespec="seconds")
            report = ExecutionReport(
                run_id=job.run_id,
                profile=job.profile,
                dry_run=dry_run,
                started_at=started_at,
                finished_at=finished_at,
                overall_success=overall_success,
                request=req,
                validation_findings=findings,
                env_results=env_results,
            )
            out_dir = output_base / job.run_id
            artifacts = write_execution_artifacts(report, out_dir)
            with self._lock:
                job.artifacts = {
                    "run_id": job.run_id,
                    "report_url": f"/api/runs/{job.run_id}/report",
                    "eml_url": f"/api/runs/{job.run_id}/eml",
                    "audit_url": f"/api/runs/{job.run_id}/audit",
                    "output_dir": str(out_dir),
                }
                job.status = "success" if overall_success else "failed"
                job.finished_at = finished_at

            self._set_step(job, "report", "done", f"Guardado en runs/{job.run_id}")
            self._append_log(job, f"Evidencias listas: {artifacts['report_html'].name} y {artifacts['reply_eml'].name}")
            notifier.notify_run_finished(
                report,
                artifacts["report_html"],
                artifacts.get("reply_eml"),
            )
            self._broadcast(job.job_id, "done", job.to_snapshot())

    def _run_env_with_steps(
        self,
        job: RunJob,
        env_cfg: TargetEnvConfig,
        req: Any,
        dry_run: bool,
    ) -> EnvironmentRunResult:
        env_key = env_cfg.key
        now_iso = datetime.now().astimezone().isoformat(timespec="seconds")

        if dry_run:
            self._set_step(job, f"{env_key}_start", "running")
            initial = "stopped" if env_cfg.simulate_stopped else "available"
            was_started = initial == "stopped" and env_cfg.allow_auto_start
            self._append_log(job, f"[{env_cfg.display_name}] [DRY-RUN] Estado inicial: {initial}")
            self._set_step(job, f"{env_key}_start", "done", f"Inicial: {initial}")

            self._set_step(job, f"{env_key}_backup", "running")
            self._append_log(job, f"[{env_cfg.display_name}] [DRY-RUN] Backup simulado de {env_cfg.database}")
            self._set_step(job, f"{env_key}_backup", "done", "Simulado 100%")

            sim_execs: list[ScriptExecResult] = []
            for idx, sp in enumerate(req.script_paths):
                sid = f"{env_key}_script_{idx}"
                self._set_step(job, sid, "running")
                self._append_log(job, f"[{env_cfg.display_name}] [DRY-RUN] Script {sp.name} simulado")
                self._set_step(job, sid, "done", "Simulado OK")
                sim_execs.append(
                    ScriptExecResult(
                        script_name=sp.name,
                        success=True,
                        exit_code=0,
                        duration_seconds=0.0,
                        completed_at=now_iso,
                        output_text="[DRY-RUN] El script no se ejecutó.",
                        error_text="",
                    )
                )

            was_stopped = was_started and env_cfg.restore_stopped_state
            self._set_step(job, f"{env_key}_stop", "running")
            final_status = "stopped (simulated)" if was_stopped else "available"
            self._set_step(
                job,
                f"{env_key}_stop",
                "done" if was_stopped else "skipped",
                final_status,
            )

            return EnvironmentRunResult(
                env_key=env_key,
                display_name=env_cfg.display_name,
                rds_identifier=env_cfg.rds_identifier,
                database_name=env_cfg.database,
                initial_status=initial,
                was_started=was_started,
                backup=BackupResult(
                    task_id="DRY-RUN",
                    task_type="BACKUP_DB",
                    database_name=env_cfg.database,
                    percent_complete=100,
                    duration_seconds=0.0,
                    lifecycle="SUCCESS",
                    backup_location=f"(simulado) {env_cfg.database}_{req.ticket_id}.bak",
                    details="Simulación dry-run: no se realizó backup real.",
                    timestamp=now_iso,
                ),
                script_exec=sim_execs[-1],
                script_execs=sim_execs,
                was_stopped=was_stopped,
                final_status=final_status,
                success=True,
            )

        provider = build_provider(env_cfg)
        initial_status = "unknown"
        was_started = False
        backup_res: Optional[BackupResult] = None
        exec_list: list[ScriptExecResult] = []
        was_stopped = False
        final_status = "unknown"
        error_message: Optional[str] = None
        success = False

        notifier = TelegramNotifier()
        try:
            self._set_step(job, f"{env_key}_start", "running")
            self._append_log(job, f"[{env_cfg.display_name}] Verificando instancia {env_cfg.rds_identifier}...")
            initial_status, was_started = provider.start_instance_if_needed()
            detail = "Encendida automáticamente" if was_started else f"Estado: {initial_status}"
            self._append_log(job, f"[{env_cfg.display_name}] {detail}")
            self._set_step(job, f"{env_key}_start", "done", detail)
            if was_started:
                notifier.notify_env_rds_started(env_cfg.display_name, env_cfg.rds_identifier)

            self._set_step(job, f"{env_key}_backup", "running")
            self._append_log(job, f"[{env_cfg.display_name}] Iniciando backup de {env_cfg.database}...")
            backup_res = provider.run_backup(req.ticket_id, job.run_id)
            notifier.notify_env_backup(env_cfg.display_name, backup_res)
            if backup_res.lifecycle != "SUCCESS":
                self._set_step(job, f"{env_key}_backup", "failed", backup_res.lifecycle)
                raise RuntimeError(f"Backup falló ({backup_res.lifecycle}): {backup_res.details}")
            self._append_log(
                job,
                f"[{env_cfg.display_name}] Backup SUCCESS (task_id={backup_res.task_id}, {backup_res.duration_seconds}s) → {backup_res.backup_location}",
            )
            self._set_step(job, f"{env_key}_backup", "done", f"{backup_res.backup_location} ({backup_res.duration_seconds}s)")

            total_scripts = len(req.script_paths)
            for idx, sp in enumerate(req.script_paths):
                sid = f"{env_key}_script_{idx}"
                self._set_step(job, sid, "running")
                self._append_log(job, f"[{env_cfg.display_name}] Ejecutando {idx + 1}/{total_scripts}: {sp.name}...")
                res_item = provider.execute_script(sp)
                exec_list.append(res_item)
                notifier.notify_env_script(env_cfg.display_name, res_item)
                if res_item.output_text:
                    for ln in res_item.output_text.splitlines():
                        self._append_log(job, f"  SQL> {ln}")
                if not res_item.success:
                    self._set_step(job, sid, "failed", f"exit={res_item.exit_code}")
                    raise RuntimeError(f"Script {sp.name} falló (exit={res_item.exit_code}): {res_item.error_text}")
                self._append_log(job, f"[{env_cfg.display_name}] {sp.name} completado en {res_item.duration_seconds}s.")
                self._set_step(job, sid, "done", f"OK ({res_item.duration_seconds}s)")
            success = True

        except Exception as exc:
            error_message = str(exc)
            self._append_log(job, f"[{env_cfg.display_name}] ERROR: {error_message}")
            with self._lock:
                for s in job.steps:
                    if s.id.startswith(f"{env_key}_") and s.status == "running":
                        s.status = "failed"
                        s.detail = error_message[:80]
                    elif s.id.startswith(f"{env_key}_script_") and s.status == "pending":
                        s.status = "skipped"
        finally:
            self._set_step(job, f"{env_key}_stop", "running")
            try:
                was_stopped, final_status = provider.stop_instance_if_needed(was_started)
                if was_stopped:
                    self._append_log(job, f"[{env_cfg.display_name}] Instancia detenida ({final_status}).")
                    self._set_step(job, f"{env_key}_stop", "done", final_status)
                    notifier.notify_env_rds_stopped(env_cfg.display_name, env_cfg.rds_identifier, final_status)
                else:
                    self._set_step(job, f"{env_key}_stop", "skipped", f"Se mantiene {final_status}")
            except Exception as stop_exc:
                final_status = f"error-stopping: {stop_exc}"
                self._append_log(job, f"[{env_cfg.display_name}] Error deteniendo RDS: {stop_exc}")
                self._set_step(job, f"{env_key}_stop", "failed", str(stop_exc)[:80])

        return EnvironmentRunResult(
            env_key=env_key,
            display_name=env_cfg.display_name,
            rds_identifier=env_cfg.rds_identifier,
            database_name=env_cfg.database,
            initial_status=initial_status,
            was_started=was_started,
            backup=backup_res,
            script_exec=exec_list[-1] if exec_list else None,
            script_execs=exec_list,
            was_stopped=was_stopped,
            final_status=final_status,
            success=success,
            error_message=error_message,
        )


live_manager = LiveRunManager()
