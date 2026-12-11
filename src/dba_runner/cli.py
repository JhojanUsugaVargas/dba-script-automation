"""CLI entrypoint for DBA SQL script automation."""

from __future__ import annotations

import argparse
import logging
import os
import sys
import uuid
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Optional

import yaml
from dotenv import load_dotenv

from .models import (
    BackupResult,
    EnvironmentRunResult,
    ExecutionReport,
    RequestSpec,
    ScriptExecResult,
    TargetEnvConfig,
)
from .providers import build_provider
from .reporter import write_execution_artifacts
from .scheduler import wait_until
from .sql_executor import run_sql_file
from .validator import validate_sql_file

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("dba_runner")


def load_environments(config_path: Path, profile: str) -> dict[str, TargetEnvConfig]:
    """Load environment definitions for the chosen profile from YAML."""
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    profiles = raw.get("profiles", {})
    if profile not in profiles:
        raise KeyError(
            f"Perfil '{profile}' no encontrado en {config_path}. Disponibles: {list(profiles)}"
        )

    result: dict[str, TargetEnvConfig] = {}
    for env_key, cfg in profiles[profile].items():
        server_val = cfg.get("server") or os.getenv(
            cfg.get("server_env", "LOCAL_SQL_SERVER"), ""
        )
        result[env_key] = TargetEnvConfig(
            key=env_key,
            display_name=cfg["display_name"],
            provider=cfg["provider"],
            server=server_val,
            database=cfg["database"],
            rds_identifier=cfg.get("rds_identifier", env_key),
            aws_region=cfg.get("aws_region", os.getenv("AWS_REGION", "us-east-1")),
            s3_backup_bucket=cfg.get("s3_backup_bucket", ""),
            s3_backup_prefix=cfg.get("s3_backup_prefix", "rds-backups"),
            user_env=cfg.get("user_env", "LOCAL_SQL_USER"),
            password_env=cfg.get("password_env", "LOCAL_SQL_PASSWORD"),
            backup_dir_env=cfg.get("backup_dir_env", "LOCAL_BACKUP_DIR"),
            simulate_stopped=bool(cfg.get("simulate_stopped", False)),
            allow_auto_start=bool(cfg.get("allow_auto_start", True)),
            restore_stopped_state=bool(cfg.get("restore_stopped_state", True)),
            ssm_bastion_target=cfg.get("ssm_bastion_target"),
            local_port=cfg.get("local_port"),
            remote_host=cfg.get("remote_host"),
            remote_port=int(cfg.get("remote_port", 1433)),
        )
    return result


def load_request(request_path: Path) -> RequestSpec:
    """Load request.yaml and resolve one or multiple SQL script paths relative to it."""
    raw = yaml.safe_load(request_path.read_text(encoding="utf-8"))
    raw_scripts = raw.get("scripts")
    if isinstance(raw_scripts, list) and raw_scripts:
        rel_list = [Path(str(s)) for s in raw_scripts]
    elif raw.get("script"):
        rel_list = [Path(str(raw["script"]))]
    else:
        raise ValueError(f"{request_path} no contiene 'script' ni 'scripts'.")

    script_paths = [
        p if p.is_absolute() else (request_path.parent / p).resolve()
        for p in rel_list
    ]
    return RequestSpec(
        ticket_id=str(raw["ticket_id"]),
        ticket_title=str(raw.get("ticket_title", "")),
        account=str(raw.get("account", "")),
        ar_ticket=str(raw.get("ar_ticket", "N/A")),
        requester_name=str(raw.get("requester_name", "")),
        requester_email=str(raw.get("requester_email", "")),
        cc_emails=list(raw.get("cc_emails", [])),
        modification_type=str(raw.get("modification_type", "")),
        database=str(raw.get("database", "")),
        environments=list(raw["environments"]),
        script_path=script_paths[0],
        script_paths=script_paths,
        scheduled_time=raw.get("scheduled_time"),
        backup_dir=raw.get("backup_dir") or None,
        allow_risky_sql=bool(raw.get("allow_risky_sql", False)),
        email_subject=str(raw.get("email_subject", "")),
    )


def resolve_env_for_request(env_cfg: TargetEnvConfig, req: RequestSpec) -> TargetEnvConfig:
    """Apply request-level database (local_sqlserver) and backup_dir overrides."""
    new_db = env_cfg.database
    if (
        env_cfg.provider == "local_sqlserver"
        and req.database
        and req.database.strip().lower() != "dbfondos"
    ):
        new_db = req.database.strip()
    new_backup_dir = req.backup_dir.strip() if req.backup_dir else env_cfg.backup_dir_override
    return replace(env_cfg, database=new_db, backup_dir_override=new_backup_dir)


def cmd_init_lab(args: argparse.Namespace) -> int:
    load_dotenv()
    envs = load_environments(Path(args.config), args.profile)
    first_env = next(iter(envs.values()))
    user = os.getenv(first_env.user_env, "").strip()
    password = os.getenv(first_env.password_env, "")
    if not user or not password:
        logger.error("Faltan credenciales en .env (%s / %s).", first_env.user_env, first_env.password_env)
        return 1

    setup_script = Path(args.setup_script).resolve()
    logger.info("Inicializando bases de laboratorio en %s...", first_env.server)
    res = run_sql_file(
        server=first_env.server,
        database="master",
        user=user,
        password=password,
        script_path=setup_script,
    )
    if res.output_text:
        print(res.output_text)
    if not res.success:
        logger.error("Error inicializando laboratorio:\n%s", res.error_text)
        return 1
    logger.info("Laboratorio local listo.")
    return 0


def _validate_all_scripts(req: RequestSpec) -> list[Any]:
    from .models import ValidationFinding

    all_findings: list[ValidationFinding] = []
    multi = len(req.script_paths) > 1
    for sp in req.script_paths:
        for f in validate_sql_file(sp, req.database):
            msg = f"[{sp.name}] {f.message}" if multi else f.message
            all_findings.append(
                ValidationFinding(
                    severity=f.severity,
                    rule=f.rule,
                    line=f.line,
                    message=msg,
                )
            )
    return all_findings


def cmd_validate(args: argparse.Namespace) -> int:
    req = load_request(Path(args.request))
    findings = _validate_all_scripts(req)
    errors = [f for f in findings if f.severity == "ERROR"]
    warnings = [f for f in findings if f.severity == "WARNING"]

    names = ", ".join(p.name for p in req.script_paths)
    print(f"Ticket: {req.ticket_id} | Scripts ({len(req.script_paths)}): {names} | Ambientes: {req.environments}")
    for f in findings:
        print(f"  [{f.severity}] {f.rule} (línea {f.line}): {f.message}")

    if not findings:
        print("  [OK] Sin hallazgos de seguridad.")
    else:
        print(f"Resumen: {len(errors)} error(es), {len(warnings)} advertencia(s).")

    if errors and req.allow_risky_sql:
        print(
            f"  [APROBADO POR DBA] allow_risky_sql=true — continuando con {len(errors)} alerta(s) de alto riesgo."
        )
        return 0

    return 1 if errors else 0


def _run_single_environment(
    env_cfg: TargetEnvConfig,
    req: RequestSpec,
    run_id: str,
    dry_run: bool,
) -> EnvironmentRunResult:
    provider = build_provider(env_cfg)
    now_iso = datetime.now().astimezone().isoformat(timespec="seconds")

    if dry_run:
        initial_status = "stopped" if env_cfg.simulate_stopped else "available"
        was_started = initial_status == "stopped" and env_cfg.allow_auto_start
        was_stopped = was_started and env_cfg.restore_stopped_state
        sim_execs = [
            ScriptExecResult(
                script_name=sp.name,
                success=True,
                exit_code=0,
                duration_seconds=0.0,
                completed_at=now_iso,
                output_text="[DRY-RUN] El script no se ejecutó.",
                error_text="",
            )
            for sp in req.script_paths
        ]
        return EnvironmentRunResult(
            env_key=env_cfg.key,
            display_name=env_cfg.display_name,
            rds_identifier=env_cfg.rds_identifier,
            database_name=env_cfg.database,
            initial_status=initial_status,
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
            final_status="stopped (simulated)" if was_stopped else "available",
            success=True,
        )

    initial_status = "unknown"
    was_started = False
    backup_res: Optional[BackupResult] = None
    exec_list: list[ScriptExecResult] = []
    was_stopped = False
    final_status = "unknown"
    error_message: Optional[str] = None
    success = False

    notifier = None
    if not dry_run:
        from .telegram_bot import TelegramNotifier
        notifier = TelegramNotifier()

    try:
        logger.info("[%s] Verificando estado de %s...", env_cfg.display_name, env_cfg.rds_identifier)
        initial_status, was_started = provider.start_instance_if_needed()
        if was_started:
            logger.info("[%s] Instancia encendida (estaba %s).", env_cfg.display_name, initial_status)
            if notifier:
                notifier.notify_env_rds_started(env_cfg.display_name, env_cfg.rds_identifier)

        logger.info("[%s] Ejecutando backup de %s...", env_cfg.display_name, env_cfg.database)
        backup_res = provider.run_backup(req.ticket_id, run_id)
        if notifier:
            notifier.notify_env_backup(env_cfg.display_name, backup_res)
        if backup_res.lifecycle != "SUCCESS":
            raise RuntimeError(
                f"El backup falló ({backup_res.lifecycle}): {backup_res.details}"
            )
        logger.info(
            "[%s] Backup completado (task_id=%s, %.2fs).",
            env_cfg.display_name,
            backup_res.task_id,
            backup_res.duration_seconds,
        )

        for idx, sp in enumerate(req.script_paths, start=1):
            logger.info(
                "[%s] Ejecutando script %d/%d: %s...",
                env_cfg.display_name,
                idx,
                len(req.script_paths),
                sp.name,
            )
            res_item = provider.execute_script(sp)
            exec_list.append(res_item)
            if notifier:
                notifier.notify_env_script(env_cfg.display_name, res_item)
            if not res_item.success:
                raise RuntimeError(
                    f"El script {sp.name} finalizó con exit code {res_item.exit_code}: {res_item.error_text}"
                )
            logger.info(
                "[%s] Script %s ejecutado correctamente (%.2fs).",
                env_cfg.display_name,
                sp.name,
                res_item.duration_seconds,
            )
        success = True
    except Exception as exc:
        error_message = str(exc)
        logger.error("[%s] Error: %s", env_cfg.display_name, error_message)
    finally:
        try:
            was_stopped, final_status = provider.stop_instance_if_needed(was_started)
            if was_stopped:
                logger.info("[%s] Instancia detenida nuevamente (%s).", env_cfg.display_name, final_status)
                if notifier:
                    notifier.notify_env_rds_stopped(env_cfg.display_name, env_cfg.rds_identifier, final_status)
        except Exception as stop_exc:
            logger.error("[%s] Error al detener instancia: %s", env_cfg.display_name, stop_exc)
            final_status = f"error-stopping: {stop_exc}"

    return EnvironmentRunResult(
        env_key=env_cfg.key,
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


def cmd_run(args: argparse.Namespace) -> int:
    load_dotenv()
    req = load_request(Path(args.request))
    envs = load_environments(Path(args.config), args.profile)

    for env_key in req.environments:
        if env_key not in envs:
            logger.error("Ambiente '%s' no existe en perfil '%s'.", env_key, args.profile)
            return 1

    findings = _validate_all_scripts(req)
    blocking = [f for f in findings if f.severity == "ERROR"]
    if blocking and not (args.allow_risky or req.allow_risky_sql):
        logger.error("Validación SQL bloqueada por %d error(es):", len(blocking))
        for f in blocking:
            logger.error("  [%s] línea %d: %s", f.rule, f.line, f.message)
        return 1

    run_at = args.run_at or (req.scheduled_time if args.respect_schedule else None)
    if run_at and not args.dry_run:
        wait_until(run_at)

    run_id = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    started_at = datetime.now().astimezone().isoformat(timespec="seconds")
    env_results: list[EnvironmentRunResult] = []
    overall_success = True

    from .telegram_bot import TelegramNotifier
    notifier = TelegramNotifier()
    source_label = "GitHub Actions" if os.getenv("GITHUB_ACTIONS") == "true" else "CLI Local"
    notifier.notify_run_started(
        ticket_id=req.ticket_id,
        database=req.database,
        environments=req.environments,
        script_names=[p.name for p in req.script_paths],
        profile=args.profile,
        dry_run=args.dry_run,
        source=source_label,
    )

    for env_key in req.environments:
        resolved_env = resolve_env_for_request(envs[env_key], req)
        res = _run_single_environment(resolved_env, req, run_id, args.dry_run)
        env_results.append(res)
        if not res.success:
            overall_success = False
            logger.error("Deteniendo flujo por falla en ambiente '%s'.", env_key)
            break

    finished_at = datetime.now().astimezone().isoformat(timespec="seconds")
    report = ExecutionReport(
        run_id=run_id,
        profile=args.profile,
        dry_run=args.dry_run,
        started_at=started_at,
        finished_at=finished_at,
        overall_success=overall_success,
        request=req,
        validation_findings=findings,
        env_results=env_results,
    )

    output_dir = Path(args.output_dir) / run_id
    artifacts = write_execution_artifacts(report, output_dir)
    logger.info("Evidencias generadas en: %s", output_dir)
    logger.info("  - Reporte HTML: %s", artifacts["report_html"])
    logger.info("  - Borrador Correo (.eml): %s", artifacts["reply_eml"])
    logger.info("  - Auditoría JSON: %s", artifacts["audit_json"])

    notifier.notify_run_finished(
        report,
        artifacts["report_html"],
        artifacts.get("reply_eml"),
    )
    return 0 if overall_success else 1


def cmd_ui(args: argparse.Namespace) -> int:
    import threading
    import webbrowser
    import uvicorn

    url = f"http://{args.host}:{args.port}"
    logger.info("Iniciando DBA Control Center en %s", url)
    if args.open:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    uvicorn.run("dba_runner.web:app", host=args.host, port=args.port, log_level="info")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dba-runner",
        description="Automatización de backups, ejecución SQL y evidencias para SQL Server / AWS RDS.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init-lab", help="Crea las bases de prueba locales en SQL Server.")
    p_init.add_argument("--config", default="config/environments.yaml")
    p_init.add_argument("--profile", default="local_lab")
    p_init.add_argument("--setup-script", default="scripts/setup_local_lab.sql")
    p_init.set_defaults(func=cmd_init_lab)

    p_val = sub.add_parser("validate", help="Valida reglas de seguridad en el script SQL.")
    p_val.add_argument("--request", required=True)
    p_val.set_defaults(func=cmd_validate)

    p_run = sub.add_parser("run", help="Ejecuta backup + script + evidencias por ambiente.")
    p_run.add_argument("--request", required=True)
    p_run.add_argument("--config", default="config/environments.yaml")
    p_run.add_argument("--profile", default="local_lab")
    p_run.add_argument("--output-dir", default="runs")
    p_run.add_argument("--dry-run", action="store_true")
    p_run.add_argument("--run-at", default=None, help="Hora local HH:MM o 'YYYY-MM-DD HH:MM'")
    p_run.add_argument("--respect-schedule", action="store_true")
    p_run.add_argument("--allow-risky", action="store_true")
    p_run.set_defaults(func=cmd_run)

    p_ui = sub.add_parser("ui", help="Inicia el portal web DBA Control Center.")
    p_ui.add_argument("--host", default="127.0.0.1")
    p_ui.add_argument("--port", type=int, default=8000)
    p_ui.add_argument("--open", action="store_true", help="Abre el navegador automáticamente.")
    p_ui.set_defaults(func=cmd_ui)

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
