"""Telegram Bot notifier, interactive DBA panel, and remote approval service."""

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

from .cli import _validate_all_scripts, load_environments, load_request
from .github_client import GitHubActionsClient
from .models import BackupResult, ExecutionReport, ScriptExecResult
from .sql_executor import run_sql_file, run_sql_query

logger = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

_DIVIDER = "━━━━━━━━━━━━━━━━━━━━"

MAIN_REPLY_KEYBOARD: dict[str, Any] = {
    "keyboard": [
        [{"text": "📊 Panel DBA"}, {"text": "📡 Estado en Vivo"}],
        [{"text": "📋 Solicitudes"}, {"text": "🐙 GitHub Actions"}],
        [{"text": "📚 Historial"}, {"text": "🗄️ Bases SQL"}],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
}


def _esc(val: Any) -> str:
    return html.escape(str(val or ""), quote=False)


def progress_bar(pct: int, width: int = 10) -> str:
    """Render a compact Unicode progress bar like `▓▓▓▓▓▓░░░░ 60%`."""
    clamped = max(0, min(100, int(pct)))
    filled = round((clamped / 100) * width)
    return f"{'▓' * filled}{'░' * (width - filled)} {clamped}%"


class TelegramNotifier:
    """Sends live-updating progress cards, buttons, and report documents to Telegram."""

    def __init__(
        self,
        token: Optional[str] = None,
        chat_id: Optional[str] = None,
    ) -> None:
        self.token = (token if token is not None else os.getenv("TELEGRAM_BOT_TOKEN", "")).strip()
        self.chat_id = (chat_id if chat_id is not None else os.getenv("TELEGRAM_CHAT_ID", "")).strip()
        self._live_message_id: Optional[int] = None
        self._live_header: str = ""
        self._live_lines: list[str] = []
        self._total_steps_est: int = 4
        self._completed_steps: int = 0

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

    def set_my_commands(self, commands: list[dict[str, str]]) -> dict[str, Any]:
        if not self.token or self.token == "CHANGE_ME":
            return {"ok": False, "skipped": True}
        try:
            with httpx.Client(timeout=10.0) as client:
                resp = client.post(
                    self._api_url("setMyCommands"),
                    json={"commands": commands},
                )
            return resp.json()
        except Exception as exc:
            logger.warning("Error registrando comandos Telegram: %s", exc)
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
        if reply_markup is not None:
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
        mime_type: str = "application/octet-stream",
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
                        files={"document": (file_path.name, fh, mime_type)},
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
        reply_markup: Optional[dict[str, Any]] = None,
        parse_mode: str = "HTML",
    ) -> dict[str, Any]:
        if not self.token:
            return {"ok": False, "skipped": True}
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text[:4090],
            "parse_mode": parse_mode,
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            with httpx.Client(timeout=10.0) as client:
                resp = client.post(self._api_url("editMessageText"), json=payload)
            return resp.json()
        except Exception as exc:
            logger.warning("Error editando mensaje Telegram: %s", exc)
            return {"ok": False, "error": str(exc)}

    # --- Live-updating progress card during DBA runs ---
    def _render_live_card(self, final_footer: str = "") -> str:
        pct = min(95, round((self._completed_steps / max(1, self._total_steps_est)) * 100))
        if final_footer:
            pct = 100
        bar = progress_bar(pct, width=10)
        steps_block = "\n".join(self._live_lines) if self._live_lines else "⏳ Iniciando pipeline..."
        footer = f"\n{_DIVIDER}\n{final_footer}" if final_footer else ""
        return f"{self._live_header}\n<code>{bar}</code>\n{_DIVIDER}\n{steps_block}{footer}"

    def _push_live_card(self, final_footer: str = "") -> None:
        text = self._render_live_card(final_footer)
        if self._live_message_id:
            res = self.edit_message_text(self.chat_id, self._live_message_id, text)
            if res.get("ok"):
                return
        res = self.send_message(text)
        if res.get("ok") and isinstance(res.get("result"), dict):
            self._live_message_id = res["result"].get("message_id")

    def notify_run_started(
        self,
        ticket_id: str,
        database: str,
        environments: list[str],
        script_names: list[str],
        profile: str,
        dry_run: bool,
        source: str = "Portal Web",
    ) -> None:
        mode = "🧪 SIMULACIÓN (Dry-Run)" if dry_run else "⚡ EJECUCIÓN REAL"
        scripts_txt = ", ".join(script_names)
        self._total_steps_est = max(2, len(environments) * (1 + len(script_names)))
        self._completed_steps = 0
        self._live_lines = []
        self._live_header = (
            f"🚀 <b>Ejecución DBA en Curso</b> · <i>{_esc(source)}</i>\n"
            f"• <b>Ticket:</b> <code>{_esc(ticket_id)}</code>  |  <b>Modo:</b> {_esc(mode)}\n"
            f"• <b>BD:</b> <code>{_esc(database)}</code>  |  <b>Ambientes:</b> <code>{_esc(', '.join(environments))}</code>\n"
            f"• <b>Perfil:</b> <code>{_esc(profile)}</code>  |  <b>Scripts:</b> <code>{_esc(scripts_txt)}</code>"
        )
        self._push_live_card()

    def notify_env_rds_started(self, display_name: str, rds_id: str) -> None:
        self._live_lines.append(f"⚡ <b>{_esc(display_name)}</b>: RDS encendida (<code>{_esc(rds_id)}</code>)")
        self._push_live_card()

    def notify_env_backup(self, display_name: str, backup: BackupResult) -> None:
        self._completed_steps += 1
        icon = "💾" if backup.lifecycle == "SUCCESS" else "❌"
        self._live_lines.append(
            f"{icon} <b>{_esc(display_name)}</b> Backup <code>{_esc(backup.lifecycle)}</code> "
            f"(task <code>{_esc(backup.task_id)}</code> · {backup.duration_seconds}s)"
        )
        self._push_live_card()

    def notify_env_script(self, display_name: str, se: ScriptExecResult) -> None:
        self._completed_steps += 1
        icon = "✅" if se.success else "❌"
        lines = [ln.strip() for ln in (se.output_text or "").splitlines() if ln.strip()]
        summary = f" — <code>{_esc(lines[-1])}</code>" if lines else ""
        self._live_lines.append(
            f"{icon} <b>{_esc(display_name)}</b> <code>{_esc(se.script_name)}</code> ({se.duration_seconds}s){summary}"
        )
        self._push_live_card()

    def notify_env_rds_stopped(self, display_name: str, rds_id: str, final_status: str) -> None:
        self._live_lines.append(
            f"🛑 <b>{_esc(display_name)}</b>: RDS detenida (<code>{_esc(final_status)}</code>)"
        )
        self._push_live_card()

    def notify_pr_created(
        self,
        ticket_id: str,
        pr_number: int,
        pr_url: str,
        branch: str,
        database: str,
        script_names: list[str],
    ) -> None:
        self.send_message(
            f"🔀 <b>Pull Request #{pr_number} abierto (GitOps)</b>\n"
            f"{_DIVIDER}\n"
            f"• <b>Ticket:</b> <code>{_esc(ticket_id)}</code>\n"
            f"• <b>Rama:</b> <code>{_esc(branch)}</code> → <code>main</code>\n"
            f"• <b>BD:</b> <code>{_esc(database)}</code>\n"
            f"• <b>Scripts ({len(script_names)}):</b> <code>{_esc(', '.join(script_names))}</code>\n"
            f"• <a href=\"{_esc(pr_url)}\">Revisar / Mergear PR en GitHub ↗</a>"
        )

    def notify_run_finished(
        self,
        report: ExecutionReport,
        report_html_path: Optional[Path] = None,
        eml_path: Optional[Path] = None,
    ) -> None:
        icon = "🟢" if report.overall_success else "🔴"
        estado = "COMPLETADO" if report.overall_success else "CON ERROR"
        dry_tag = " (DRY-RUN)" if report.dry_run else ""
        footer = (
            f"{icon} <b>{_esc(estado)}{dry_tag}</b> · Run <code>{_esc(report.run_id)}</code>"
        )
        if self._live_header:
            self._push_live_card(final_footer=footer)
        else:
            self.send_message(
                f"{icon} <b>Cierre DBA — {_esc(estado)}{dry_tag}</b>\n"
                f"• <b>Ticket:</b> <code>{_esc(report.request.ticket_id)}</code>\n"
                f"• <b>Run ID:</b> <code>{_esc(report.run_id)}</code>"
            )
        if report_html_path and report_html_path.exists():
            self.send_document(
                report_html_path,
                caption=f"📄 Reporte evidencia {report.request.ticket_id} ({report.run_id})",
                mime_type="text/html",
            )
        if eml_path and eml_path.exists():
            self.send_document(
                eml_path,
                caption=f"✉️ Borrador Outlook {report.request.ticket_id} ({report.run_id})",
                mime_type="message/rfc822",
            )


class TelegramBotService:
    """Interactive Telegram DBA Control Panel, command router & remote approval handler."""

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
            notifier.set_my_commands([
                {"command": "menu", "description": "Abrir Panel Principal DBA"},
                {"command": "estado", "description": "Estado de ejecución en vivo"},
                {"command": "solicitudes", "description": "Listar y ejecutar scripts SQL"},
                {"command": "github", "description": "Monitor de GitHub Actions"},
                {"command": "historial", "description": "Últimas corridas y evidencias"},
                {"command": "bases", "description": "Bases de datos en SQL Server"},
                {"command": "ayuda", "description": "Ver ayuda de comandos"},
            ])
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

    def send_panel_welcome(self) -> dict[str, Any]:
        """Send the interactive main DBA panel + persistent bottom keyboard."""
        notifier = self._notifier()
        text, inline_kb = self._build_screen("menu")
        res = notifier.send_message(
            "🤖 <b>DBA Control Center conectado</b>\nUsa los botones de abajo o el panel interactivo:",
            reply_markup=MAIN_REPLY_KEYBOARD,
        )
        notifier.send_message(text, reply_markup=inline_kb)
        return res

    # --- Screen Builders for Rich In-Place Interactive UI ---
    def _root(self) -> Path:
        return self._project_root or Path(".")

    def _compute_metrics(self) -> dict[str, Any]:
        root = self._root()
        req_files = sorted((root / "requests").glob("*/request.yaml")) if (root / "requests").exists() else []
        audit_files = sorted((root / "runs").glob("*/audit.json"), reverse=True) if (root / "runs").exists() else []

        ok_runs = 0
        backups_ok = 0
        for af in audit_files:
            try:
                d = json.loads(af.read_text(encoding="utf-8"))
                if d.get("overall_success"):
                    ok_runs += 1
                for er in d.get("env_results") or []:
                    bkp = er.get("backup") or {}
                    if bkp.get("lifecycle") == "SUCCESS":
                        backups_ok += 1
            except Exception:
                continue

        total_runs = len(audit_files)
        pct = round((ok_runs / total_runs) * 100) if total_runs else 0
        return {
            "requests": len(req_files),
            "runs": total_runs,
            "ok_runs": ok_runs,
            "pct": pct,
            "backups_ok": backups_ok,
            "server": os.getenv("LOCAL_SQL_SERVER", r"MDGOTINT64335\INSTANCIALOCAL"),
        }

    def _build_screen(self, screen: str) -> tuple[str, dict[str, Any]]:
        root = self._root()

        if screen == "menu":
            m = self._compute_metrics()
            text = (
                f"🎛 <b>DBA CONTROL CENTER</b>\n"
                f"{_DIVIDER}\n"
                f"🖥 <b>SQL Server:</b> <code>{_esc(m['server'])}</code>\n"
                f"📋 <b>Solicitudes:</b> <code>{m['requests']}</code>   |   💾 <b>Backups OK:</b> <code>{m['backups_ok']}</code>\n"
                f"🚀 <b>Ejecuciones:</b> <code>{m['ok_runs']}/{m['runs']}</code> exitosas\n"
                f"📈 <b>Tasa de éxito:</b> <code>{progress_bar(m['pct'])}</code>\n"
                f"{_DIVIDER}\n"
                f"<i>Selecciona una sección para operar o monitorear:</i>"
            )
            kb = {
                "inline_keyboard": [
                    [
                        {"text": "📡 Estado en Vivo", "callback_data": "nav:estado"},
                        {"text": "📋 Solicitudes", "callback_data": "nav:solicitudes"},
                    ],
                    [
                        {"text": "🐙 GitHub Actions", "callback_data": "nav:github"},
                        {"text": "📚 Historial", "callback_data": "nav:historial"},
                    ],
                    [
                        {"text": "🗄️ Bases SQL", "callback_data": "nav:bases"},
                        {"text": "🔄 Actualizar", "callback_data": "nav:menu"},
                    ],
                ]
            }
            return text, kb

        if screen == "estado":
            from .live_runner import live_manager

            jobs = live_manager.list_jobs()
            if jobs:
                latest = jobs[0]
                steps = latest.get("steps", [])
                done_cnt = sum(1 for s in steps if s.get("status") in ("done", "skipped"))
                pct = round((done_cnt / max(1, len(steps))) * 100)
                icons = {"done": "🟢", "running": "⏳", "failed": "🔴", "skipped": "⏭", "pending": "⬜"}
                steps_txt = "\n".join(
                    f"{icons.get(s['status'], '⬜')} {_esc(s['title'])}"
                    + (f" — <i>{_esc(s['detail'])}</i>" if s.get("detail") else "")
                    for s in steps
                )
                text = (
                    f"📡 <b>ESTADO EN VIVO — <code>{_esc(latest['ticket_id'])}</code></b>\n"
                    f"Perfil: <code>{_esc(latest['profile'])}</code> · Estado: <b>{_esc(latest['status'].upper())}</b>\n"
                    f"<code>{progress_bar(pct)}</code>\n"
                    f"{_DIVIDER}\n{steps_txt}"
                )
            else:
                audits = sorted((root / "runs").glob("*/audit.json"), reverse=True) if (root / "runs").exists() else []
                if audits:
                    d = json.loads(audits[0].read_text(encoding="utf-8"))
                    req = d.get("request") or {}
                    icon = "🟢" if d.get("overall_success") else "🔴"
                    text = (
                        f"📡 <b>ESTADO EN VIVO</b>\n"
                        f"{_DIVIDER}\n"
                        f"Sin ejecuciones corriendo ahora mismo.\n\n"
                        f"📄 <b>Última corrida guardada:</b>\n"
                        f"{icon} <b>{_esc(req.get('ticket_id'))}</b> (<code>{_esc(d.get('run_id'))}</code>)\n"
                        f"Perfil: <code>{_esc(d.get('profile'))}</code> · {_esc(d.get('started_at'))}"
                    )
                else:
                    text = (
                        f"📡 <b>ESTADO EN VIVO</b>\n"
                        f"{_DIVIDER}\n"
                        f"Sin ejecuciones en curso ni historial guardado todavía.\n"
                        f"Usa <b>📋 Solicitudes</b> para lanzar una prueba."
                    )
            kb = {
                "inline_keyboard": [
                    [
                        {"text": "🔄 Actualizar", "callback_data": "nav:estado"},
                        {"text": "📋 Ir a Solicitudes", "callback_data": "nav:solicitudes"},
                    ],
                    [{"text": "⬅️ Menú Principal", "callback_data": "nav:menu"}],
                ]
            }
            return text, kb

        if screen == "solicitudes":
            req_root = root / "requests"
            req_files = sorted(req_root.glob("*/request.yaml")) if req_root.exists() else []
            if not req_files:
                return (
                    f"📋 <b>SOLICITUDES SQL</b>\n{_DIVIDER}\n📭 No hay solicitudes guardadas en <code>requests/</code>.",
                    {"inline_keyboard": [[{"text": "⬅️ Menú Principal", "callback_data": "nav:menu"}]]},
                )
            self._request_index_map = [rf.relative_to(root).as_posix() for rf in req_files[:8]]
            keyboard: list[list[dict[str, str]]] = []
            lines: list[str] = []
            for idx, rf in enumerate(req_files[:8]):
                try:
                    spec = load_request(rf)
                    findings = _validate_all_scripts(spec)
                    errs = sum(1 for f in findings if f.severity == "ERROR")
                    badge = "🟢" if errs == 0 else ("🟡" if spec.allow_risky_sql else "🟠")
                    names = ", ".join(p.name for p in spec.script_paths)
                    lines.append(
                        f"{badge} <b>{_esc(spec.ticket_id)}</b> · <code>{_esc(spec.database)}</code>\n"
                        f"   📄 <code>{_esc(names)}</code>"
                    )
                    keyboard.append([
                        {"text": f"🧪 Simular {spec.ticket_id}", "callback_data": f"req_dry:{idx}"},
                        {"text": f"▶ Ejecutar {spec.ticket_id}", "callback_data": f"req_run:{idx}"},
                    ])
                except Exception:
                    continue
            keyboard.append([
                {"text": "🔄 Actualizar", "callback_data": "nav:solicitudes"},
                {"text": "⬅️ Menú Principal", "callback_data": "nav:menu"},
            ])
            text = f"📋 <b>SOLICITUDES DISPONIBLES</b>\n{_DIVIDER}\n" + "\n\n".join(lines)
            return text, {"inline_keyboard": keyboard}

        if screen == "github":
            res = GitHubActionsClient().list_workflow_runs(limit=5)
            if not res.get("ok"):
                text = f"🐙 <b>GITHUB ACTIONS</b>\n{_DIVIDER}\n⚠️ {_esc(res.get('error'))}"
            else:
                runs = res.get("runs", [])
                if not runs:
                    text = f"🐙 <b>GITHUB ACTIONS</b>\n{_DIVIDER}\nℹ️ Sin corridas registradas aún."
                else:
                    lines = []
                    for r in runs:
                        st = r.get("conclusion") or r.get("status")
                        icon = "🟢" if st == "success" else ("⏳" if r.get("status") in ("queued", "in_progress", "waiting") else "🔴")
                        lines.append(
                            f"{icon} <b>#{r['run_number']} {_esc(r['name'])}</b> — <code>{_esc(st)}</code>\n"
                            f"   <a href=\"{_esc(r['html_url'])}\">Abrir en GitHub ↗</a>"
                        )
                    text = f"🐙 <b>GITHUB ACTIONS (Últimas 5)</b>\n{_DIVIDER}\n" + "\n\n".join(lines)
            kb = {
                "inline_keyboard": [
                    [
                        {"text": "🔄 Actualizar", "callback_data": "nav:github"},
                        {"text": "⬅️ Menú Principal", "callback_data": "nav:menu"},
                    ]
                ]
            }
            return text, kb

        if screen == "historial":
            runs_dir = root / "runs"
            audits = sorted(runs_dir.glob("*/audit.json"), reverse=True) if runs_dir.exists() else []
            if not audits:
                return (
                    f"📚 <b>HISTORIAL Y EVIDENCIAS</b>\n{_DIVIDER}\n📭 Aún no hay ejecuciones guardadas en <code>runs/</code>.",
                    {
                        "inline_keyboard": [
                            [
                                {"text": "📋 Ir a Solicitudes", "callback_data": "nav:solicitudes"},
                                {"text": "⬅️ Menú Principal", "callback_data": "nav:menu"},
                            ]
                        ]
                    },
                )
            lines = []
            keyboard = []
            for af in audits[:5]:
                try:
                    d = json.loads(af.read_text(encoding="utf-8"))
                    req = d.get("request") or {}
                    run_id = d.get("run_id") or af.parent.name
                    ticket = req.get("ticket_id", "RUN")
                    icon = "🟢" if d.get("overall_success") else "🔴"
                    dry = " [DRY]" if d.get("dry_run") else ""
                    lines.append(
                        f"{icon} <b>{_esc(ticket)}</b>{dry} · <code>{_esc(d.get('profile'))}</code>\n"
                        f"   🕒 {_esc(d.get('started_at'))}"
                    )
                    row = []
                    if (af.parent / "report.html").exists():
                        row.append({"text": f"📄 HTML {ticket}", "callback_data": f"send_html:{run_id}"})
                    if (af.parent / "reply_draft.eml").exists():
                        row.append({"text": f"✉️ EML {ticket}", "callback_data": f"send_eml:{run_id}"})
                    if row:
                        keyboard.append(row)
                except Exception:
                    continue
            keyboard.append([
                {"text": "🔄 Actualizar", "callback_data": "nav:historial"},
                {"text": "⬅️ Menú Principal", "callback_data": "nav:menu"},
            ])
            text = (
                f"📚 <b>HISTORIAL Y EVIDENCIAS (Últimas 5)</b>\n"
                f"{_DIVIDER}\n" + "\n\n".join(lines) + "\n\n<i>Toca un botón para recibir el HTML o .EML aquí:</i>"
            )
            return text, {"inline_keyboard": keyboard}

        if screen == "bases":
            load_dotenv(root / ".env", override=False)
            server = os.getenv("LOCAL_SQL_SERVER", "").strip()
            user = os.getenv("LOCAL_SQL_USER", "").strip()
            password = os.getenv("LOCAL_SQL_PASSWORD", "")
            bkp_dir = os.getenv("LOCAL_BACKUP_DIR", r"C:\SQL Server\Backup").strip()
            dbs_txt = "⚠️ Sin credenciales configuradas."
            if server and user and password:
                try:
                    rc, stdout, stderr = run_sql_query(
                        server=server,
                        database="master",
                        user=user,
                        password=password,
                        query="SET NOCOUNT ON; SELECT name FROM sys.databases WHERE database_id > 4 AND state_desc = 'ONLINE' ORDER BY name;",
                        timeout_seconds=8,
                    )
                    if rc == 0:
                        dbs = [
                            ln.strip() for ln in stdout.splitlines()
                            if ln.strip() and not ln.strip().startswith("---") and ln.strip().lower() != "name"
                        ]
                        dbs_txt = "\n".join(f"• <code>{_esc(db)}</code>" for db in dbs) or "<i>Sin BDs de usuario</i>"
                    else:
                        dbs_txt = f"⚠️ Error consultando SQL: {_esc(stderr or stdout)}"
                except Exception as exc:
                    dbs_txt = f"⚠️ Error: {_esc(exc)}"

            text = (
                f"🗄️ <b>BASES DE DATOS EN LÍNEA</b>\n"
                f"{_DIVIDER}\n"
                f"🖥 <b>Instancia:</b> <code>{_esc(server)}</code>\n"
                f"💾 <b>Carpeta Backups:</b> <code>{_esc(bkp_dir)}</code>\n"
                f"{_DIVIDER}\n{dbs_txt}"
            )
            kb = {
                "inline_keyboard": [
                    [
                        {"text": "♻️ Reiniciar Lab Local", "callback_data": "lab_init"},
                        {"text": "🔄 Actualizar", "callback_data": "nav:bases"},
                    ],
                    [{"text": "⬅️ Menú Principal", "callback_data": "nav:menu"}],
                ]
            }
            return text, kb

        return self._build_screen("menu")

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
        notifier = self._notifier()

        button_map = {
            "📊 Panel DBA": "menu",
            "📡 Estado en Vivo": "estado",
            "📋 Solicitudes": "solicitudes",
            "🐙 GitHub Actions": "github",
            "📚 Historial": "historial",
            "🗄️ Bases SQL": "bases",
        }
        if text in button_map:
            body, kb = self._build_screen(button_map[text])
            notifier.send_message(body, reply_markup=kb, chat_id=chat_id)
            return

        cmd = text.split()[0].lower().split("@")[0]

        if cmd in ("/start", "/menu"):
            notifier.send_message(
                "🎛 <b>DBA Control Center</b> — Teclado rápido activado abajo.",
                reply_markup=MAIN_REPLY_KEYBOARD,
                chat_id=chat_id,
            )
            body, kb = self._build_screen("menu")
            notifier.send_message(body, reply_markup=kb, chat_id=chat_id)
            return

        if cmd in ("/ayuda", "/help"):
            notifier.send_message(
                f"🤖 <b>DBA Control Center — Ayuda</b>\n"
                f"{_DIVIDER}\n"
                f"Usa los botones inferiores o estos comandos:\n"
                f"• /menu — Panel Principal interactivo\n"
                f"• /estado — Ejecución activa y progreso\n"
                f"• /solicitudes — Listar y lanzar scripts SQL\n"
                f"• /github — Estado de GitHub Actions\n"
                f"• /historial — Últimas 5 corridas + HTML/.EML\n"
                f"• /ultimo — Última corrida ejecutada\n"
                f"• /bases — BDs en línea en SQL Server",
                reply_markup=MAIN_REPLY_KEYBOARD,
                chat_id=chat_id,
            )
            return

        screen_cmds = {
            "/estado": "estado",
            "/solicitudes": "solicitudes",
            "/github": "github",
            "/historial": "historial",
            "/ultimo": "historial",
            "/bases": "bases",
        }
        if cmd in screen_cmds:
            body, kb = self._build_screen(screen_cmds[cmd])
            notifier.send_message(body, reply_markup=kb, chat_id=chat_id)
            return

        notifier.send_message(
            "Comando no reconocido. Toca <b>📊 Panel DBA</b> o envía /ayuda.",
            reply_markup=MAIN_REPLY_KEYBOARD,
            chat_id=chat_id,
        )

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

        mode = "🧪 SIMULACIÓN (Dry-Run)" if dry_run else "⚡ EJECUCIÓN REAL"
        scripts_txt = ", ".join(p.name for p in spec.script_paths)
        alert_txt = (
            f"\n🟠 <b>Alertas SQL:</b> {len(errors)} (requiere aprobación DBA)"
            if errors
            else "\n🟢 <b>Validación SQL:</b> limpia"
        )
        msg = (
            f"🛡 <b>SOLICITUD DE APROBACIÓN DBA</b>\n"
            f"{_DIVIDER}\n"
            f"• <b>Ticket:</b> <code>{_esc(spec.ticket_id)}</code>\n"
            f"• <b>Modo:</b> {_esc(mode)} · Perfil: <code>{_esc(profile)}</code>\n"
            f"• <b>BD:</b> <code>{_esc(spec.database)}</code> · Ambientes: <code>{_esc(', '.join(spec.environments))}</code>\n"
            f"• <b>Scripts:</b> <code>{_esc(scripts_txt)}</code>"
            f"{alert_txt}\n"
            f"{_DIVIDER}\n"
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

        if data.startswith("nav:"):
            screen = data.split(":", 1)[1]
            notifier.answer_callback_query(cb_id)
            body, kb = self._build_screen(screen)
            if msg_id:
                notifier.edit_message_text(chat_id, msg_id, body, reply_markup=kb)
            else:
                notifier.send_message(body, reply_markup=kb, chat_id=chat_id)
            return

        if data == "lab_init":
            root = self._root()
            load_dotenv(root / ".env", override=False)
            envs = load_environments(root / "config" / "environments.yaml", "local_lab")
            first_env = next(iter(envs.values()))
            res = run_sql_file(
                server=first_env.server,
                database="master",
                user=os.getenv(first_env.user_env, ""),
                password=os.getenv(first_env.password_env, ""),
                script_path=root / "scripts" / "setup_local_lab.sql",
            )
            notifier.answer_callback_query(
                cb_id,
                "♻️ Laboratorio reiniciado (250 filas)" if res.success else "❌ Error reiniciando lab",
            )
            return

        if data.startswith("send_html:") or data.startswith("send_eml:"):
            kind, run_id = data.split(":", 1)
            safe_run = Path(run_id).name
            target_file = self._root() / "runs" / safe_run / (
                "report.html" if kind == "send_html" else "reply_draft.eml"
            )
            if not target_file.exists():
                notifier.answer_callback_query(cb_id, "Archivo no encontrado.")
                return
            notifier.answer_callback_query(cb_id, f"Enviando {target_file.name}...")
            notifier.send_document(
                target_file,
                caption=f"📎 {target_file.name} ({safe_run})",
                chat_id=chat_id,
                mime_type="text/html" if kind == "send_html" else "message/rfc822",
            )
            return

        if data.startswith("req_dry:") or data.startswith("req_run:"):
            dry = data.startswith("req_dry:")
            idx_str = data.split(":", 1)[1]
            idx = int(idx_str) if idx_str.isdigit() else -1
            if idx < 0 or idx >= len(self._request_index_map):
                notifier.answer_callback_query(cb_id, "Lista desactualizada. Toca 📋 Solicitudes.")
                return
            req_path = self._request_index_map[idx]
            notifier.answer_callback_query(cb_id, "Preparando tarjeta de aprobación...")
            self.request_approval(
                request_path=req_path,
                profile="local_lab",
                dry_run=dry,
                run_at=None,
                allow_risky=True,
                project_root=self._root(),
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

            root = self._root()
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
