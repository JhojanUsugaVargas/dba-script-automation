"""GitHub Actions REST API client for monitoring and dispatching DBA workflows."""

from __future__ import annotations

import os
import re
from typing import Any, Union

import httpx

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


class GitHubActionsClient:
    """Reads GITHUB_OWNER, GITHUB_REPO, and GITHUB_TOKEN from environment."""

    def __init__(self) -> None:
        self.owner = os.getenv("GITHUB_OWNER", "JhojanUsugaVargas").strip()
        self.repo = os.getenv("GITHUB_REPO", "dba-script-automation").strip()
        self.token = os.getenv("GITHUB_TOKEN", "").strip()
        self.base_url = "https://api.github.com"

    def is_configured(self) -> bool:
        return bool(self.token) and self.token != "CHANGE_ME"

    def get_status(self) -> dict[str, Any]:
        return {
            "configured": self.is_configured(),
            "owner": self.owner,
            "repo": self.repo,
            "repo_url": f"https://github.com/{self.owner}/{self.repo}",
            "actions_url": f"https://github.com/{self.owner}/{self.repo}/actions",
        }

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.is_configured():
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _handle_error(self, resp: httpx.Response) -> str:
        if resp.status_code == 401:
            return "Token de GitHub inválido o expirado (401). Verifica GITHUB_TOKEN en .env."
        if resp.status_code == 403:
            return "Sin permisos suficientes en GitHub (403). El token necesita permisos 'repo' y 'workflow'."
        if resp.status_code == 404:
            return (
                f"Repositorio {self.owner}/{self.repo} o workflow no encontrado (404). "
                "Verifica que el repo exista en GitHub y tenga los workflows en main."
            )
        return f"Error de GitHub API ({resp.status_code}): {resp.text[:250]}"

    def list_workflow_runs(self, limit: int = 15) -> dict[str, Any]:
        if not self.is_configured():
            return {
                "ok": False,
                "configured": False,
                "error": "GITHUB_TOKEN no configurado en .env.",
                "runs": [],
            }

        url = f"{self.base_url}/repos/{self.owner}/{self.repo}/actions/runs"
        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.get(url, headers=self._headers(), params={"per_page": limit})
            if resp.status_code != 200:
                return {
                    "ok": False,
                    "configured": True,
                    "error": self._handle_error(resp),
                    "runs": [],
                }
            data = resp.json()
            runs = []
            for r in data.get("workflow_runs", []):
                runs.append(
                    {
                        "id": r["id"],
                        "run_number": r.get("run_number"),
                        "name": r.get("name"),
                        "display_title": r.get("display_title"),
                        "status": r.get("status"),
                        "conclusion": r.get("conclusion"),
                        "event": r.get("event"),
                        "head_branch": r.get("head_branch"),
                        "actor": (r.get("actor") or {}).get("login", ""),
                        "created_at": r.get("created_at"),
                        "updated_at": r.get("updated_at"),
                        "html_url": r.get("html_url"),
                    }
                )
            return {"ok": True, "configured": True, "runs": runs}
        except httpx.HTTPError as exc:
            return {
                "ok": False,
                "configured": True,
                "error": f"No se pudo conectar con GitHub API: {exc}",
                "runs": [],
            }

    def get_run_jobs(self, run_id: int) -> dict[str, Any]:
        if not self.is_configured():
            return {"ok": False, "error": "GITHUB_TOKEN no configurado.", "jobs": []}

        url = f"{self.base_url}/repos/{self.owner}/{self.repo}/actions/runs/{run_id}/jobs"
        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.get(url, headers=self._headers())
            if resp.status_code != 200:
                return {"ok": False, "error": self._handle_error(resp), "jobs": []}
            jobs = []
            for j in resp.json().get("jobs", []):
                jobs.append(
                    {
                        "id": j["id"],
                        "name": j.get("name"),
                        "status": j.get("status"),
                        "conclusion": j.get("conclusion"),
                        "runner_name": j.get("runner_name"),
                        "started_at": j.get("started_at"),
                        "completed_at": j.get("completed_at"),
                        "html_url": j.get("html_url"),
                        "steps": [
                            {
                                "number": st.get("number"),
                                "name": st.get("name"),
                                "status": st.get("status"),
                                "conclusion": st.get("conclusion"),
                            }
                            for st in j.get("steps", [])
                        ],
                    }
                )
            return {"ok": True, "jobs": jobs}
        except httpx.HTTPError as exc:
            return {"ok": False, "error": f"Error consultando jobs: {exc}", "jobs": []}

    def get_run_artifacts(self, run_id: int) -> dict[str, Any]:
        if not self.is_configured():
            return {"ok": False, "error": "GITHUB_TOKEN no configurado.", "artifacts": []}

        url = f"{self.base_url}/repos/{self.owner}/{self.repo}/actions/runs/{run_id}/artifacts"
        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.get(url, headers=self._headers())
            if resp.status_code != 200:
                return {"ok": False, "error": self._handle_error(resp), "artifacts": []}
            artifacts = [
                {
                    "id": a["id"],
                    "name": a.get("name"),
                    "size_in_bytes": a.get("size_in_bytes"),
                    "created_at": a.get("created_at"),
                }
                for a in resp.json().get("artifacts", [])
            ]
            return {"ok": True, "artifacts": artifacts}
        except httpx.HTTPError as exc:
            return {"ok": False, "error": f"Error consultando artefactos: {exc}", "artifacts": []}

    def dispatch_execute_workflow(
        self,
        request_path: str,
        profile: str,
        dry_run: bool,
        run_at: str = "",
        ref: str = "main",
    ) -> dict[str, Any]:
        if not self.is_configured():
            return {"ok": False, "error": "GITHUB_TOKEN no configurado en .env."}

        url = f"{self.base_url}/repos/{self.owner}/{self.repo}/actions/workflows/execute-sql.yml/dispatches"
        payload = {
            "ref": ref,
            "inputs": {
                "request_path": request_path,
                "profile": profile,
                "dry_run": "true" if dry_run else "false",
                "run_at": run_at or "",
            },
        }
        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.post(url, headers=self._headers(), json=payload)
            if resp.status_code in (201, 204):
                return {
                    "ok": True,
                    "message": "Workflow disparado en GitHub Actions. Aparecerá en la lista en unos segundos.",
                    "actions_url": f"https://github.com/{self.owner}/{self.repo}/actions",
                }
            return {"ok": False, "error": self._handle_error(resp)}
        except httpx.HTTPError as exc:
            return {"ok": False, "error": f"Error disparando workflow: {exc}"}

    def get_job_logs(self, job_id: int) -> dict[str, Any]:
        if not self.is_configured():
            return {"ok": False, "error": "GITHUB_TOKEN no configurado.", "logs": ""}

        url = f"{self.base_url}/repos/{self.owner}/{self.repo}/actions/jobs/{job_id}/logs"
        try:
            with httpx.Client(timeout=20.0, follow_redirects=True) as client:
                resp = client.get(url, headers=self._headers())
            if resp.status_code != 200:
                return {"ok": False, "error": self._handle_error(resp), "logs": ""}
            cleaned = _ANSI_ESCAPE_RE.sub("", resp.text)
            return {"ok": True, "job_id": job_id, "logs": cleaned}
        except httpx.HTTPError as exc:
            return {"ok": False, "error": f"Error descargando logs: {exc}", "logs": ""}

    def download_artifact_zip(self, artifact_id: int) -> tuple[bool, Union[bytes, str]]:
        if not self.is_configured():
            return False, "GITHUB_TOKEN no configurado."

        url = f"{self.base_url}/repos/{self.owner}/{self.repo}/actions/artifacts/{artifact_id}/zip"
        try:
            with httpx.Client(timeout=30.0, follow_redirects=True) as client:
                resp = client.get(url, headers=self._headers())
            if resp.status_code != 200:
                return False, self._handle_error(resp)
            return True, resp.content
        except httpx.HTTPError as exc:
            return False, f"Error descargando artefacto: {exc}"
