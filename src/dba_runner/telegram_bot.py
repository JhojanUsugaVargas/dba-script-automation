"""Telegram Bot notifier, monitoring commands, and remote DBA approval service."""

from __future__ import annotations

import html
import json
import logging
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional

import httpx
from dotenv import load_dotenv

from .cli import _validate_all_scripts, load_request
from .github_client import GitHubActionsClient
from .models import BackupResult, ExecutionReport, ScriptExecResult

logger = logging.getLogger(__name__)


def _esc(val: Any) -> str:
    return html.escape(str(val or ""), quote=False)


class TelegramNotifier:
    """Sends real-time operational notifications and HTML reports to Telegram."""

    def __init__(
        self,
        token: Optional[str] = None,
        chat_id: Optional[str] = None,
    ) -> None:
        self.token = (token if token is not None else os.getenv("TELEGRAM_BOT_TOKEN", "")).strip()
        self.chat_id = (chat_id if chat_id is not None else os.getenv("TELEGRAM_CHAT_ID", "")).strip()

    def is_configured(self) -> bool:
        return (
            bool(self.token)
            and self.token != "CHANGE_ME"
            and bool(self.chat_id)
            and self.chat_id != "CHANGE_ME"
        )

    def _api_url(self, method: str) -> str:
        return f"https://api.telegram.org/bot{self.token}/{method}"

    def get_me(self) -> dict[str, Any]:
        if not self.token or self.token == "CHANGE_ME":
            return {"ok": False, "error": "TELEGRAM_BOT_TOKEN no configurado."}
        try:
            with httpx.Client(timeout=10.0) as client:
                resp = client.get(self._api_url("getMe"))
            data = resp.json()
            if resp.status_code == 200 and data.get("ok"):
                return {"ok": True, "bot": data["result"]}
            return {"ok": False, "error": data.get("description", f"HTTP {resp.status_code}")}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def send_message(
        self,
        text: str,
        reply_markup: Optional[dict[str, Any]] = None,
        parse_mode: str = "HTML",
        chat_id: Optional[str] = None,
    ) -> dict[str, Any]:
        target_chat = (chat_id or self.chat_id).strip()
        if not self.token or self.token == "CHANGE_ME" or not target_chat or target_chat == "CHANGE_ME":
            return {"ok": False, "skipped": True}
        payload: dict[str, Any] = {
            "chat_id": target_chat,
            "text": text[:4090],
            "parse_mode": parse_mode,
            "disable_web_page_preview": True,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.post(self._api_url("sendMessage"), json=payload)
            return resp.json()
        except Exception as exc:
            logger.warning("Error enviando mensaje a Telegram: %s", exc)
            return {"ok": False, "error": str(exc)}

    def send_document(
        self,
        file_path: Path,
        caption: str = "",
        chat_id: Optional[str] = None,
    ) -> dict[str, Any]:
        target_chat = (chat_id or self.chat_id).strip()
        if not self.is_configured() or not file_path.exists():
            return {"ok": False, "skipped": True}
        try:
            with httpx.Client(timeout=30.0) as client:
                with file_path.open("rb") as fh:
                    resp = client.post(
                        self._api_url("sendDocument"),
                        data={"chat_id": target_chat, "caption": caption[:1000]},
                        files={"document": (file_path.name, fh, "text/html")},
                    )
            return resp.json()
        except Exception as exc:
            logger.warning("Error enviando documento a Telegram: %s", exc)
            return {"ok": False, "error": str(exc)}

    def answer_callback_query(self, callback_query_id: str, text: str = "") -> None:
        if not self.token:
            return
        try:
            with httpx.Client(timeout=10.0) as client:
                client.post(
                    self._api_url("answerCallbackQuery"),
                    json={"callback_query_id": callback_query_id, "text": text[:190]},
                )
        except Exception as exc:
            logger.warning("Error respondiendo callback Telegram: %s", exc)

    def edit_message_text(
        self,
        chat_id: str,
        message_id: int,
        text: str,
        parse_mode: str = "HTML",
    ) -> None:
        if not self.token:
            return
        try:
            with httpx.Client(timeout=10.0) as client:
                client.post(
                    self._api_url("editMessageText"),
                    json={
                        "chat_id": chat_id,
                        "message_id": message_id,
                        "text": text[:4090],
                        "parse_mode": parse_mode,
                        "disable_web_page_preview": True,
                    },
                )
        except Exception as exc:
            logger.warning("Error editando mensaje Telegram: %s", exc)

    # --- High-level DBA event formatters ---
    def notify_run_started(
        self,
        ticket_id: str,
        database: str,
        environments: list[str],
        script_names: list[str],
        profile: str,
        dry_run: bool,
        source: str = "Portal Local",
    ) -> None:
        mode = "SIMULACIÓN (Dry-Run)" if dry_run else "EJECUCIÓN REAL"
        scripts_txt = ", ".join(script_names)
        msg = (
            f"🚀 <b>Inicio de Ejecución DBA</b> [{_esc(source)}]\n"
            f"• <b>Ticket:</b> <code>{_esc(ticket_id)}</code>\n"
            f"• <b>Modo:</b> {_esc(mode)} | Perfil: <code>{_esc(profile)}</code>\n"
            f"• <b>BD:</b> <code>{_esc(database)}</code> | Ambientes: <code>{_esc(', '.join(environments))}</code>\n"
            f"• <b>Scripts ({len(script_names)}):</b> <code>{_esc(scripts_txt)}</code>"
        )
        self.send_message(msg)

    def notify_env_rds_started(self, display_name: str, rds_id: str) -> None:
        self.send_message(
            f"⚡ <b>[{_esc(display_name)}]</b> RDS encendida: <code>{_esc(rds_id)}</code>"
        )

    def notify_env_backup(self, display_name: str, backup: BackupResult) -> None:
        icon = "💾" if backup.lifecycle == "SUCCESS" else "❌"
        self.send_message(
            f"{icon} <b>[{_esc(display_name)}] Backup {_esc(backup.lifecycle)}</b>\n"
            f"• <b>BD:</b> <code>{_esc(backup.database_name)}</code> | task_id: <code>{_esc(backup.task_id)}</code> ({backup.duration_seconds}s)\n"
            f"• <b>Ubicación:</b> <code>{_esc(backup.backup_location)}</code>"
        )

    def notify_env_script(self, display_name: str, se: ScriptExecResult) -> None:
        icon = "⚙️" if se.success else "❌"
        status = "OK" if se.success else f"ERROR (exit={se.exit_code})"
        lines = [ln.strip() for ln in (se.output_text or "").splitlines() if ln.strip()]
        tail = "\n".join(lines[-5:]) if lines else "(sin mensajes)"
        self.send_message(
            f"{icon} <b>[{_esc(display_name)}] Script <code>{_esc(se.script_name)}</code> — {_esc(status)}</b> ({se.duration_seconds}s)\n"
            f"<pre>{_esc(tail)}</pre>"
        )

    def notify_env_rds_stopped(self, display_name: str, rds_id: str, final_status: str) -> None:
        self.send_message(
            f"🛑 <b>[{_esc(display_name)}]</b> RDS detenida: <code>{_esc(rds_id)}</code> ({_esc(final_status)})"
        )

    def notify_run_finished(
        self,
        report: ExecutionReport,
        report_html_path: Optional[Path] = None,
    ) -> None:
        icon = "✅" if report.overall_success else "❌"
        estado = "COMPLETADO" if report.overall_success else "CON ERROR"
        dry_tag = " (DRY-RUN)" if report.dry_run else ""
        msg = (
            f"{icon} <b>Cierre de Ejecución — {_esc(estado)}{dry_tag}</b>\n"
            f"• <b>Ticket:</b> <code>{_esc(report.request.ticket_id)}</code>\n"
            f"• <b>Run ID:</b> <code>{_esc(report.run_id)}</code>\n"
            f"• <b>Ambientes:</b> {len(report.env_results)} procesado(s)"
        )
        self.send_message(msg)
        if report_html_path and report_html_path.exists():
            self.send_document(
                report_html_path,
                caption=f"Reporte evidencia {report.request.ticket_id} ({report.run_id})",
            )


class TelegramBotService:
    """Long-polling Telegram command & remote approval handler."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._project_root: Optional[Path] = None
        self._offset: int = 0
        self._bot_username: str = ""
        self._pending_approvals: dict[str, dict[str, Any]] = {}
        self._request_index_map: list[str] = []

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def get_status(self) -> dict[str, Any]:
        notifier = self._notifier()
        bot_user = self._bot_username
        if notifier.is_configured() and not bot_user:
            me = notifier.get_me()
            if me.get("ok"):
                bot_user = me["bot"].get("username", "")
                self._bot_username = bot_user
        return {
            "configured": notifier.is_configured(),
            "polling_active": self.is_running(),
            "bot_username": bot_user,
        }

    def _notifier(self) -> TelegramNotifier:
        if self._project_root:
            load_dotenv(self._project_root / ".env", override=False)
        return TelegramNotifier()

    def start(self, project_root: Path) -> None:
        self._project_root = project_root
        load_dotenv(project_root / ".env", override=False)
        notifier = self._notifier()
        if not notifier.is_configured():
            logger.info("Telegram no configurado; polling deshabilitado.")
            return
        if self.is_running():
            return
        me = notifier.get_me()
        if me.get("ok"):
            self._bot_username = me["bot"].get("username", "")
            logger.info("Bot de Telegram conectado: @%s", self._bot_username)
        else:
            logger.warning("No se pudo verificar bot de Telegram: %s", me.get("error"))
            return

        self._stop_event.clear()
        self._thread = threading.Thread(target=self._poll_loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _poll_loop(self) -> None:
        notifier = self._notifier()
        while not self._stop_event.is_set():
            try:
                with httpx.Client(timeout=25.0) as client:
                    resp = client.get(
                        notifier._api_url("getUpdates"),
                        params={
                            "offset": self._offset,
                            "timeout": 20,
                            "allowed_updates": json.dumps(["message", "callback_query"]),
                        },
                    )
                if resp.status_code == 200:
                    data = resp.json()
                    for upd in data.get("result", []):
                        self._offset = max(self._offset, int(upd["update_id"]) + 1)
                        self.handle_update(upd)
                else:
                    time.sleep(3.0)
            except Exception as exc:
                logger.debug("Telegram polling error: %s", exc)
                time.sleep(3.0)

    def _is_authorized(self, chat_id: Any) -> bool:
        allowed = self._notifier().chat_id
        return bool(allowed) and str(chat_id) == str(allowed)

    def handle_update(self, update: dict[str, Any]) -> None:
        if "message" in update:
            msg = update["message"]
            chat_id = (msg.get("chat") or {}).get("id")
            if not self._is_authorized(chat_id):
                logger.warning("Mensaje ignorado de chat no autorizado: %s", chat_id)
                return
            text = (msg.get("text") or "").strip()
            if text:
                self._handle_command(str(chat_id), text)
        elif "callback_query" in update:
            cb = update["callback_query"]
            chat_id = ((cb.get("message") or {}).get("chat") or {}).get("id")
            if not self._is_authorized(chat_id):
                logger.warning("Callback ignorado de chat no autorizado: %s", chat_id)
                return
            self._handle_callback(cb)

    def _handle_command(self, chat_id: str, text: str) -> None:
        cmd = text.split()[0].lower().split("@")[0]
        notifier = self._notifier()

        if cmd in ("/start", "/ayuda", "/help"):
            notifier.send_message(
                "🤖 <b>DBA Control Center — Bot de Monitoreo</b>\n\n"
                "Comandos disponibles:\n"
                "• /estado — Ejecución activa y progreso paso a paso\n"
                "• /ultimo — Resumen de la última corrida\n"
                "• /historial — Últimas 5 ejecuciones\n"
                "• /github — Estado de pipelines en GitHub Actions\n"
                "• /solicitudes — Listar solicitudes y lanzar desde Telegram\n"
                "• /ayuda — Mostrar este menú",
                chat_id=chat_id,
            )
            return

        if cmd == "/estado":
            from .live_runner import live_manager

            jobs = live_manager.list_jobs()
            if not jobs:
                notifier.send_message("ℹ️ No hay ejecuciones en sesión actual. Usa /ultimo para ver la última guardada.", chat_id=chat_id)
                return
            latest = jobs[0]
            icons = {"done": "✅", "running": "⏳", "failed": "❌", "skipped": "⏭", "pending": "⬜"}
            steps_txt = "\n".join(
                f"{icons.get(s['status'], '⬜')} {_esc(s['title'])}"
                + (f" — <i>{_esc(s['detail'])}</i>" if s.get("detail") else "")
                for s in latest.get("steps", [])
            )
            notifier.send_message(
                f"📡 <b>Estado Actual — Ticket <code>{_esc(latest['ticket_id'])}</code></b> ({_esc(latest['status'].upper())})\n"
                f"Perfil: <code>{_esc(latest['profile'])}</code>\n\n{steps_txt}",
                chat_id=chat_id,
            )
            return

        if cmd in ("/ultimo", "/historial"):
            runs_dir = (self._project_root or Path(".")) / "runs"
            audits = sorted(runs_dir.glob("*/audit.json"), reverse=True) if runs_dir.exists() else []
            if not audits:
                notifier.send_message("📭 Aún no hay ejecuciones registradas en <code>runs/</code>.", chat_id=chat_id)
                return
            limit = 1 if cmd == "/ultimo" else 5
            lines = []
            for af in audits[:limit]:
                try:
                    d = json.loads(af.read_text(encoding="utf-8"))
                    req = d.get("request") or {}
                    ok = d.get("overall_success")
                    icon = "✅" if ok else "❌"
                    dry = " [DRY-RUN]" if d.get("dry_run") else ""
                    lines.append(
                        f"{icon} <b>{_esc(req.get('ticket_id'))}</b>{dry}\n"
                        f"   Run: <code>{_esc(d.get('run_id'))}</code> | Perfil: <code>{_esc(d.get('profile'))}</code>\n"
                        f"   Fecha: {_esc(d.get('started_at'))}"
                    )
                except Exception:
                    continue
            title = "📄 <b>Última Ejecución</b>" if limit == 1 else "📚 <b>Últimas Ejecuciones</b>"
            notifier.send_message(f"{title}\n\n" + "\n\n".join(lines), chat_id=chat_id)
            return

        if cmd == "/github":
            res = GitHubActionsClient().list_workflow_runs(limit=5)
            if not res.get("ok"):
                notifier.send_message(f"⚠️ GitHub: {_esc(res.get('error'))}", chat_id=chat_id)
                return
            runs = res.get("runs", [])
            if not runs:
                notifier.send_message("ℹ️ Sin corridas en GitHub Actions.", chat_id=chat_id)
                return
            lines = []
            for r in runs:
                st = r.get("conclusion") or r.get("status")
                icon = "✅" if st == "success" else ("⏳" if r.get("status") in ("queued", "in_progress", "waiting") else "❌")
                lines.append(
                    f"{icon} <b>#{r['run_number']} {_esc(r['name'])}</b> — <code>{_esc(st)}</code>\n"
                    f"   <a href=\"{_esc(r['html_url'])}\">Abrir en GitHub</a>"
                )
            notifier.send_message("🐙 <b>GitHub Actions (últimas 5)</b>\n\n" + "\n".join(lines), chat_id=chat_id)
            return

        if cmd == "/solicitudes":
            req_root = (self._project_root or Path(".")) / "requests"
            req_files = sorted(req_root.glob("*/request.yaml")) if req_root.exists() else []
            if not req_files:
                notifier.send_message("📭 No hay solicitudes guardadas.", chat_id=chat_id)
                return
            self._request_index_map = [rf.relative_to(self._project_root).as_posix() for rf in req_files[:8]]
            keyboard = []
            lines = []
            for idx, rf in enumerate(req_files[:8]):
                try:
                    spec = load_request(rf)
                    names = ", ".join(p.name for p in spec.script_paths)
                    lines.append(f"{idx + 1}. <b>{_esc(spec.ticket_id)}</b> — <code>{_esc(names)}</code> ({_esc(spec.database)})")
                    keyboard.append([
                        {"text": f"🧪 Simular {spec.ticket_id}", "callback_data": f"req_dry:{idx}"},
                        {"text": f"▶ Ejecutar {spec.ticket_id}", "callback_data": f"req_run:{idx}"},
                    ])
                except Exception:
                    continue
            notifier.send_message(
                "📋 <b>Solicitudes disponibles</b>\n\n" + "\n".join(lines),
                reply_markup={"inline_keyboard": keyboard},
                chat_id=chat_id,
            )
            return

        notifier.send_message("Comando no reconocido. Envía /ayuda para ver las opciones.", chat_id=chat_id)

    def request_approval(
        self,
        request_path: str,
        profile: str,
        dry_run: bool,
        run_at: Optional[str],
        allow_risky: bool,
        project_root: Path,
    ) -> dict[str, Any]:
        self._project_root = project_root
        notifier = self._notifier()
        if not notifier.is_configured():
            raise RuntimeError("Telegram no está configurado en .env.")

        full_req = (project_root / request_path).resolve()
        spec = load_request(full_req)
        findings = _validate_all_scripts(spec)
        errors = [f for f in findings if f.severity == "ERROR"]

        approval_id = uuid.uuid4().hex[:10]
        record = {
            "approval_id": approval_id,
            "status": "pending",
            "request_path": request_path,
            "profile": profile,
            "dry_run": dry_run,
            "run_at": run_at,
            "allow_risky": bool(allow_risky or spec.allow_risky_sql or len(errors) > 0),
            "ticket_id": spec.ticket_id,
            "job_id": None,
            "error": None,
        }
        with self._lock:
            self._pending_approvals[approval_id] = record

        mode = "SIMULACIÓN (Dry-Run)" if dry_run else "EJECUCIÓN REAL"
        scripts_txt = ", ".join(p.name for p in spec.script_paths)
        alert_txt = f"\n⚠️ <b>Alertas SQL:</b> {len(errors)} (requiere aprobación DBA)" if errors else "\n✅ <b>Validación SQL:</b> limpia"
        msg = (
            f"🛡 <b>Solicitud de Aprobación DBA</b>\n"
            f"• <b>Ticket:</b> <code>{_esc(spec.ticket_id)}</code>\n"
            f"• <b>Modo:</b> {_esc(mode)} | Perfil: <code>{_esc(profile)}</code>\n"
            f"• <b>BD:</b> <code>{_esc(spec.database)}</code> | Ambientes: <code>{_esc(', '.join(spec.environments))}</code>\n"
            f"• <b>Scripts:</b> <code>{_esc(scripts_txt)}</code>"
            f"{alert_txt}\n\n"
            f"¿Apruebas ejecutar este requerimiento?"
        )
        markup = {
            "inline_keyboard": [[
                {"text": "✅ Aprobar y ejecutar", "callback_data": f"approve:{approval_id}"},
                {"text": "❌ Cancelar", "callback_data": f"reject:{approval_id}"},
            ]]
        }
        resp = notifier.send_message(msg, reply_markup=markup)
        if not resp.get("ok"):
            raise RuntimeError(resp.get("error") or resp.get("description") or "Error enviando solicitud a Telegram.")
        return record

    def get_approval(self, approval_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            rec = self._pending_approvals.get(approval_id)
            return dict(rec) if rec else None

    def _handle_callback(self, cb: dict[str, Any]) -> None:
        cb_id = cb["id"]
        data = cb.get("data") or ""
        msg = cb.get("message") or {}
        chat_id = str((msg.get("chat") or {}).get("id", ""))
        msg_id = msg.get("message_id")
        notifier = self._notifier()

        if data.startswith("req_dry:") or data.startswith("req_run:"):
            dry = data.startswith("req_dry:")
            idx_str = data.split(":", 1)[1]
            idx = int(idx_str) if idx_str.isdigit() else -1
            if idx < 0 or idx >= len(self._request_index_map):
                notifier.answer_callback_query(cb_id, "Lista desactualizada. Envía /solicitudes de nuevo.")
                return
            req_path = self._request_index_map[idx]
            notifier.answer_callback_query(cb_id, "Preparando aprobación...")
            self.request_approval(
                request_path=req_path,
                profile="local_lab",
                dry_run=dry,
                run_at=None,
                allow_risky=True,
                project_root=self._project_root or Path("."),
            )
            return

        if ":" not in data:
            notifier.answer_callback_query(cb_id, "Acción desconocida.")
            return

        action, approval_id = data.split(":", 1)
        with self._lock:
            rec = self._pending_approvals.get(approval_id)
            if not rec:
                notifier.answer_callback_query(cb_id, "Solicitud expirada o no encontrada.")
                return
            if rec["status"] != "pending":
                notifier.answer_callback_query(cb_id, f"Ya procesada ({rec['status']}).")
                return

            if action == "reject":
                rec["status"] = "rejected"
                notifier.answer_callback_query(cb_id, "Ejecución cancelada.")
                if msg_id:
                    notifier.edit_message_text(
                        chat_id,
                        msg_id,
                        f"❌ <b>Cancelado por DBA</b> — Ticket <code>{_esc(rec['ticket_id'])}</code>",
                    )
                return

            if action == "approve":
                rec["status"] = "approved"

        if action == "approve":
            from .live_runner import live_manager

            root = self._project_root or Path(".")
            try:
                job = live_manager.start_job(
                    request_path=(root / rec["request_path"]).resolve(),
                    config_path=root / "config" / "environments.yaml",
                    profile=rec["profile"],
                    dry_run=rec["dry_run"],
                    run_at=rec["run_at"],
                    allow_risky=rec["allow_risky"],
                    output_base=root / "runs",
                )
                with self._lock:
                    rec["job_id"] = job.job_id
                notifier.answer_callback_query(cb_id, "✅ Aprobado e iniciando...")
                if msg_id:
                    notifier.edit_message_text(
                        chat_id,
                        msg_id,
                        f"✅ <b>Aprobado por DBA</b> — Ticket <code>{_esc(rec['ticket_id'])}</code>\n"
                        f"Job iniciado: <code>{_esc(job.job_id)}</code>",
                    )
            except Exception as exc:
                with self._lock:
                    rec["status"] = "failed"
                    rec["error"] = str(exc)
                notifier.answer_callback_query(cb_id, "Error iniciando job.")
                if msg_id:
                    notifier.edit_message_text(
                        chat_id,
                        msg_id,
                        f"❌ <b>Error iniciando</b> — {_esc(exc)}",
                    )


telegram_service = TelegramBotService()
